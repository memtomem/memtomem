"""Configuration system using Pydantic Settings."""

from __future__ import annotations

import copy
import math
import os
import pathlib
import re
import stat
from collections.abc import Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal, cast, get_args

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, EnvSettingsSource, SettingsConfigDict

from memtomem._file_access import (
    expand_setting_path,
    inaccessible_path_message,
    stat_if_present,
)
from memtomem.chunking.code_languages import (
    DEFAULT_SUPPORTED_EXTENSIONS,
    NEVER_INDEX_EXTENSIONS,
    normalize_extension,
)
from memtomem.errors import ConfigPathAccessError
from memtomem.constants import (
    InvalidNameError,
    default_system_prefixes,
    validate_writable_namespace,
)
from memtomem._runtime_paths import scrub_text
from memtomem.secret_masking import refuse_masked

# Process-wide dedupe set for drop+warn messages on reserved internal extensions.
_WARNED_DROPPED_EXTENSIONS: set[frozenset[str]] = set()


@dataclass(frozen=True)
class MergeStrategy:
    """Declares how multiple sources contribute to a ``list[*]`` field.

    Read at runtime by the ``config.d/`` fragment loader. Attach to list
    fields via ``Annotated[list[X], APPEND]`` / ``Annotated[list[X], REPLACE]``
    so the strategy is co-located with the field definition and enforced by
    ``test_config_overrides.py`` (every ``list[*]`` field must declare one).

    - ``APPEND`` — each source's values are concatenated, duplicates
      removed. Use for lists where each element is independent (memory
      directories, exclude patterns, webhook events).
    - ``REPLACE`` — the highest-priority source wins; lower-priority
      lists are discarded. Use for positional tuning knobs where element
      order or length carries semantic meaning (RRF weights, importance
      weights).
    """

    mode: Literal["append", "replace"]


APPEND = MergeStrategy("append")
REPLACE = MergeStrategy("replace")


class ConfigModel(BaseModel):
    """Base for config sections and nested config entries (#1522).

    Sub-configs deliberately do not inherit ``BaseSettings`` — env binding
    flows exclusively through ``Mem2MemConfig``'s ``MEMTOMEM_`` prefix. This
    base preserves the strictness ``BaseSettings`` used to provide: unknown
    keys are rejected (a typo like ``MEMTOMEM_EMBEDDING__TYPO`` or a stray
    key in ``config.json``/``config.d`` fails loudly instead of being
    silently dropped) and defaults run through field validators.
    """

    # hide_input_in_errors: an error's text goes to logs, tracebacks and replies,
    # and a rejected value can be a credential or hold one (#4379).
    model_config = ConfigDict(extra="forbid", validate_default=True, hide_input_in_errors=True)


class EmbeddingConfig(ConfigModel):
    provider: str = "none"
    model: str = ""
    dimension: int = 0
    onnx_variant: Literal["fp32", "int8-arm64", "int8-avx2", "int8-avx512", "int8-avx512-vnni"] = (
        "fp32"
    )
    onnx_artifact_path: str = ""
    base_url: str = ""
    api_key: str = ""
    batch_size: int = 64
    # Local FastEmbed/ONNX batch cap. Kept separate from ``batch_size`` so
    # memory-safe CPU inference defaults do not reduce throughput for the
    # latency-bound OpenAI/Ollama providers. FastEmbed defaults to 256; a
    # single long input then pads that whole batch and can multiply activation
    # RSS. Read on every embed call, so this setting is runtime-mutable.
    onnx_batch_size: int = 8
    max_concurrent_batches: int = 4
    # Actual tokenizer limit for local ONNX embedding. bge-m3 advertises an
    # 8192-token context; one oversized chunk can therefore drive multi-GB
    # attention activations even though indexing is sequential. ``0`` restores
    # the model's own limit. Values above the model limit never widen it.
    # Restart-required because FastEmbed caches the configured tokenizer with
    # the model instance. Ignored by the network-bound providers.
    max_sequence_tokens: int = 1024
    # Disable ONNX Runtime's CPU memory arena by default. The arena can retain
    # multi-GB peak allocations after a long local indexing run even when
    # inference is serialized. This changes allocator reuse only, not vectors,
    # so it deliberately stays outside the embedding policy fingerprint.
    # Restart-required because ORT session options are fixed at model load.
    # Set true only as an explicit compatibility/throughput escape hatch.
    onnx_cpu_mem_arena: bool = False
    # ONNX Runtime intra-op thread cap for the local fastembed provider.
    # Default 4 — caps ONNX so a bulk reindex doesn't pin every physical
    # core and starve the web server / other apps. Live diagnosis of #640
    # showed the prior default (0 = ORT default = all cores) made a normal
    # indexing run feel like a hang because nothing else on the machine
    # could respond. Set to 0 to opt back into ORT's default (all physical
    # cores) for maximum throughput on dedicated machines; set to any
    # other small integer for finer control. Forwarded to
    # ``fastembed.TextEmbedding(threads=...)``; ignored by the
    # network-bound providers (Ollama, OpenAI). Bounds ORT's intra-op pool
    # only — does not affect numpy/scipy thread pools (use OMP_NUM_THREADS
    # for those).
    #
    # Restart-required, intentionally excluded from ``MUTABLE_FIELDS``: the
    # ``TextEmbedding`` instance is cached on first use, so a runtime change
    # would not take effect until restart anyway. Same precedent as
    # ``rerank.provider``/``model``/``api_key`` below.
    threads: int = 4
    # Per-chunk progress emission gate for the SSE indexing stream.
    # The index engine only forwards ``chunk_progress`` events to the
    # stream when a single file produces more than this many chunks —
    # avoids spamming the UI with one event per tiny file. Semantics:
    #   * ``> 0`` (default): emit only when ``chunks_total > threshold``.
    #   * ``0``: always emit (debug affordance — useful when validating
    #     the SSE plumbing on small fixtures, or when a user reports
    #     "I never see chunk_progress" and you want to confirm the
    #     event flows at all).
    # Runtime-mutable: the gate lives in the engine, not in cached
    # embedder state, so a config change takes effect on the next file.
    #
    # Why 32 (vs ``batch_size`` default 64)? Files producing ≤ batch_size
    # chunks finish in one batch — there's no mid-progress to show, so
    # any threshold ≥ batch_size would suppress them naturally. Picking
    # 32 = batch_size/2 means "1-batch files stay quiet, 2+-batch files
    # start ticking", which is the natural break-point between "instant"
    # and "user wonders if anything is happening". Adjustable per
    # operator preference.
    progress_threshold: int = 32

    @model_validator(mode="after")
    def cpu_model_defaults(self) -> "EmbeddingConfig":
        from memtomem.embedding.embeddinggemma import (
            EMBEDDINGGEMMA2_DIMENSION,
            embeddinggemma2_contract_error,
            is_embeddinggemma2,
        )
        from memtomem.embedding.memtomem_small import (
            MEMTOMEM_SMALL_DIMENSION,
            MEMTOMEM_SMALL_MAX_TOKENS,
            is_memtomem_small,
            memtomem_small_contract_error,
        )
        from memtomem.embedding.profiles import e5_contract_error, is_bge_m3, is_e5

        auto_selected = self.provider.lower() == "onnx" and not self.model
        if auto_selected:
            object.__setattr__(self, "model", "multilingual-e5-small")
        if self.provider.lower() == "onnx" and is_e5(self.model):
            for key, value in {
                "dimension": 384,
                "max_sequence_tokens": 512,
                "threads": 2,
                "onnx_batch_size": 4,
            }.items():
                if key not in self.model_fields_set:
                    object.__setattr__(self, key, value)
            error = e5_contract_error(
                self.model,
                self.dimension,
                self.max_sequence_tokens,
                auto_selected=auto_selected,
            )
            if error:
                raise ValueError(error)
        if self.provider.lower() == "onnx" and is_embeddinggemma2(self.model):
            if "dimension" not in self.model_fields_set:
                object.__setattr__(self, "dimension", EMBEDDINGGEMMA2_DIMENSION)
            error = embeddinggemma2_contract_error(self.model, self.dimension, self.onnx_variant)
            if error:
                raise ValueError(error)
        small = self.provider.lower() == "onnx" and is_memtomem_small(self.model)
        if small:
            for key, value in {
                "dimension": MEMTOMEM_SMALL_DIMENSION,
                "max_sequence_tokens": MEMTOMEM_SMALL_MAX_TOKENS,
            }.items():
                if key not in self.model_fields_set:
                    object.__setattr__(self, key, value)
            error = memtomem_small_contract_error(
                self.model, self.dimension, self.max_sequence_tokens, self.onnx_variant
            )
            if error:
                raise ValueError(error)
        if self.onnx_variant == "fp32" and self.onnx_artifact_path and not small:
            raise ValueError(
                "onnx_artifact_path is only used for explicit quantized variants "
                "and memtomem-embed-small"
            )
        if self.onnx_variant != "fp32":
            if self.provider.lower() != "onnx" or not (is_e5(self.model) or is_bge_m3(self.model)):
                raise ValueError("quantized CPU profiles support ONNX E5-small and BGE-M3 only")
            if not self.onnx_artifact_path:
                raise ValueError("quantized ONNX requires a verified onnx_artifact_path")
        return self

    @field_validator("dimension")
    @classmethod
    def dimension_non_negative(cls, v: int) -> int:
        if v < 0:
            raise ValueError("must be non-negative (0 = no embeddings)")
        return v

    @field_validator("batch_size", "onnx_batch_size", "max_concurrent_batches")
    @classmethod
    def must_be_positive(cls, v: int, info: ValidationInfo) -> int:
        if v <= 0:
            raise ValueError(f"{info.field_name} must be positive, got {v}")
        if info.field_name == "onnx_batch_size" and v > 256:
            raise ValueError("onnx_batch_size must be at most 256")
        return v

    @field_validator("threads")
    @classmethod
    def threads_non_negative(cls, v: int) -> int:
        if v < 0:
            raise ValueError("threads must be non-negative (0 = ORT default)")
        return v

    @field_validator("max_sequence_tokens")
    @classmethod
    def max_sequence_tokens_non_negative(cls, v: int) -> int:
        if v < 0:
            raise ValueError("max_sequence_tokens must be non-negative (0 = model limit)")
        return v

    @field_validator("progress_threshold")
    @classmethod
    def progress_threshold_non_negative(cls, v: int) -> int:
        if v < 0:
            raise ValueError("progress_threshold must be non-negative (0 = always emit)")
        return v


def embedding_policy_fingerprint(config: EmbeddingConfig) -> str:
    """Stable identity for settings that change the generated vector space."""
    provider = config.provider.strip().lower() or "none"
    if provider == "onnx":
        from memtomem.embedding.embeddinggemma import embeddinggemma2_policy, is_embeddinggemma2
        from memtomem.embedding.memtomem_small import is_memtomem_small, memtomem_small_policy
        from memtomem.embedding.profiles import (
            E5_REVISION,
            E5_TOKENIZER_SHA256,
            is_e5,
            variant_identity,
        )

        extra = ""
        if is_e5(config.model):
            extra = f":e5={E5_REVISION}:tokenizer={E5_TOKENIZER_SHA256}:mean:l2:query-passage:v1"
        elif is_embeddinggemma2(config.model):
            extra = embeddinggemma2_policy()
        elif is_memtomem_small(config.model):
            extra = memtomem_small_policy()
        variant = getattr(config, "onnx_variant", "fp32")
        if variant != "fp32":
            extra += f":{variant}:{variant_identity(config.onnx_artifact_path)}"
        return f"onnx:v1:max_sequence_tokens={config.max_sequence_tokens}{extra}"
    return f"{provider}:v1"


def stored_policy_variant_conflict(
    stored_policy: str | None, rebuilt: EmbeddingConfig
) -> str | None:
    """Why *rebuilt* cannot run over vectors stamped with *stored_policy*, or None.

    Reads only the ONNX variant component of a policy written by
    :func:`embedding_policy_fingerprint`: a quantized variant appends
    ``:{variant}:{manifest sha256}``. The rest of a stored policy cannot be
    trusted for this, because storage init backfills a missing policy from
    whichever config first opens the store (``none:v1`` included). The
    variant component can: variants and their suffix shipped together, after
    the policy row itself, so a policy without the suffix was written for fp32
    vectors, and a backfill never writes one. Callers check only stores that
    hold vectors; an empty store has nothing to protect.

    EmbeddingGemma 2 and memtomem's own small model are compared whole instead.
    Every policy written for their vectors names the pinned files and prompts, so
    any other policy means the vectors came from somewhere else.
    """
    from memtomem.embedding.embeddinggemma import is_embeddinggemma2
    from memtomem.embedding.memtomem_small import MEMTOMEM_SMALL_MODEL, is_memtomem_small
    from memtomem.embedding.profiles import CPU_VARIANTS, variant_identity

    quantized = frozenset(CPU_VARIANTS[1:])
    policy = stored_policy or ""
    small = is_memtomem_small(rebuilt.model)
    if rebuilt.provider.strip().lower() == "onnx" and (small or is_embeddinggemma2(rebuilt.model)):
        if policy == embedding_policy_fingerprint(rebuilt):
            return None
        return (
            f"the stored vectors (policy {policy!r}) were not built with this version's "
            f"{MEMTOMEM_SMALL_MODEL if small else 'embeddinggemma-2'} files and prompts, so they cannot be reused; configure the model you "
            "want, run apply_current, which deletes the stored vectors, then "
            "'mm index --force <path>' to re-embed"
        )
    parts = policy.split(":")
    stored_variant = parts[-2] if len(parts) >= 2 and parts[-2] in quantized else "fp32"
    variant = rebuilt.onnx_variant
    if variant == "fp32":
        if stored_variant == "fp32":
            return None
        return (
            f"the stored vectors were built with onnx_variant={stored_variant!r} "
            f"(stored policy {policy!r}) but the running config keeps fp32; set "
            f"embedding.onnx_variant={stored_variant!r} with its onnx_artifact_path, "
            "or run apply_current to re-embed"
        )
    try:
        identity = variant_identity(rebuilt.onnx_artifact_path)
    except ValueError as exc:
        return str(exc)
    if policy.startswith("onnx:") and policy.endswith(f":{variant}:{identity}"):
        return None
    return (
        f"the running config keeps onnx_variant={variant!r} from "
        f"{rebuilt.onnx_artifact_path!r}, but the stored vectors were built with "
        f"onnx_variant={stored_variant!r}"
        + (" from a different artifact" if stored_variant == variant else "")
        + f" (stored policy {policy!r}); set embedding.onnx_variant and "
        "embedding.onnx_artifact_path to what the store was built with, or run "
        "apply_current to re-embed"
    )


class StorageConfig(ConfigModel):
    backend: str = "sqlite"
    sqlite_path: Path = Path("~/.memtomem/memtomem.db")
    collection_name: str = "memories"


class SearchConfig(ConfigModel):
    default_top_k: int = 10
    bm25_candidates: int = 50
    dense_candidates: int = 50
    rrf_k: int = 60
    enable_bm25: bool = True
    enable_dense: bool = True
    tokenizer: str = "unicode61"  # "unicode61" or "kiwipiepy"
    rrf_weights: Annotated[list[float], REPLACE] = Field(
        default_factory=lambda: [1.0, 1.0]
    )  # [BM25, Dense]

    @field_validator("rrf_weights", mode="before")
    @classmethod
    def _rrf_weights_fusion_can_honor(cls, v: object) -> object:
        # ``mode="before"`` so the raw value is checked ahead of pydantic's
        # coercion — otherwise ``[True, False]`` arrives as ``[1.0, 0.0]``
        # and a boolean sneaks past the numeric-type rule. The helper is
        # defined below at module level (shared with FIELD_CONSTRAINTS);
        # forward reference is fine — validation runs at instantiation.
        _validate_rrf_weights(v)
        return v

    cache_ttl: float = 30.0  # search result cache TTL in seconds
    # Namespaces starting with any of these prefixes are excluded from
    # *default* search (``namespace=None``) but remain retrievable with an
    # explicit namespace argument. Keeps system-generated buckets
    # (auto_archive targets, auto_consolidate ``archive:summary`` summaries)
    # *and* per-agent private buckets (``agent-runtime:<id>``) out of
    # day-to-day results while preserving their audit trail. Set to an
    # empty list to restore the pre-Phase-A.5 behavior where every
    # namespace is searchable by default. The default list is sourced from
    # ``memtomem.constants.default_system_prefixes`` so multi_agent and
    # CLI code can derive the same prefix without re-declaring the literal.
    system_namespace_prefixes: Annotated[list[str], APPEND] = Field(
        default_factory=default_system_prefixes
    )

    @field_validator("default_top_k", "bm25_candidates", "dense_candidates", "rrf_k")
    @classmethod
    def must_be_positive(cls, v: int, info: ValidationInfo) -> int:
        if v <= 0:
            raise ValueError(f"{info.field_name} must be positive, got {v}")
        return v

    @field_validator("tokenizer")
    @classmethod
    def valid_tokenizer(cls, v: str) -> str:
        allowed = {"unicode61", "kiwipiepy"}
        if v not in allowed:
            raise ValueError(f"tokenizer must be one of {allowed}")
        return v

    @field_validator("system_namespace_prefixes")
    @classmethod
    def prefix_count_capped(cls, v: list[str]) -> list[str]:
        # Cap catches dynamic-generation mistakes at startup rather than
        # emitting a runaway N × M LIKE clause every search call. 10 is
        # generous — real configs are expected to have 1-3 entries.
        if len(v) > 10:
            raise ValueError(
                f"system_namespace_prefixes has {len(v)} entries; cap is 10. "
                "Did you accidentally generate prefixes dynamically?"
            )
        # SQLite's LIKE reads a bound pattern only up to its first NUL, so the
        # SQL exclusion would compare with the part before it exactly while
        # ``has_namespace_prefix`` compares the whole prefix (#3554).
        for index, prefix in enumerate(v):
            if "\x00" in prefix:
                raise ValueError(
                    f"system_namespace_prefixes[{index}] = {prefix!r} contains a NUL "
                    "character; SQLite reads a LIKE pattern only up to its first NUL, "
                    "so this prefix would not hide what it names"
                )
        return v


def _default_memory_dirs() -> list[Path]:
    """Build default memory_dirs.

    Only the single canonical user dir ``~/.memtomem/memories`` is returned.
    Provider memory dirs (Claude Code per-project memory, Claude plans, Codex
    memories) are added explicitly via the ``mm init`` wizard's
    "Provider memory folders" step; existing installs that previously relied
    on the legacy ``indexing.auto_discover`` flag get a one-shot migration
    from :func:`_migrate_auto_discover_once`.
    """
    return [Path("~/.memtomem/memories")]


#: Tokens reserved, on top of body and context, for what composing them costs:
#: the ``\n\n`` separator and the tokenizer's special tokens (BERT-family
#: models add two). Small and fixed on purpose — see the use site in
#: ``IndexingConfig``.
_COMPOSED_INPUT_RESERVE = 8


class IndexingConfig(ConfigModel):
    memory_dirs: Annotated[list[Path], APPEND] = Field(
        default_factory=lambda: _default_memory_dirs()
    )
    # Project-tier index roots (ADR-0011). Each entry MUST resolve under a
    # ``<X>/.memtomem/memories`` or ``<X>/.memtomem/memories.local`` directory
    # so the path classifier can derive the scope without a side table. Empty
    # by default; users opt in via ``mm mem init`` (#1700 — writes through
    # ``register_project_memory_dir``) or by editing the config directly.
    # Sibling of ``memory_dirs`` so the wizard / Sources tab / auto-discover
    # migration stay scope-unaware.
    project_memory_dirs: Annotated[list[Path], APPEND] = Field(default_factory=list)
    # Index roots memtomem reads but never writes: an Obsidian vault, a docs
    # checkout, any directory whose files another tool owns. Files under these
    # roots are indexed and searchable like any other source, but every memory
    # mutation surface refuses to rewrite them (``source_read_only``), so a
    # chunk edit or delete cannot rewrite bytes the user did not hand us.
    #
    # Deliberately *not* a write-scope tier: the read-only promise covers the
    # memory ingress/mutation surfaces, not every file write in the process —
    # ``mem_export``, the ``mm context`` artifact Store and the ``mm wiki`` all
    # write wherever their own roots point.
    #
    # Enforcement lives at those surfaces (every write target is checked with
    # ``IndexEngine.is_read_only_source``; the pairing is enforced by
    # ``test_read_only_target_gate_parity.py``). ``check_read_only_roots_disjoint``
    # below is configuration validation, NOT the enforcement mechanism: it was
    # once argued to be sufficient on its own, which was wrong — a writable root
    # can hold a symlink into a protected one, so neither configured root
    # contains the other and the write still lands in the protected tree.
    read_only_memory_dirs: Annotated[list[Path], APPEND] = Field(default_factory=list)
    # Dirs whose files other tools delete on their own (Claude Code plans,
    # Codex memories), where the indexed chunks are the only copy left. A
    # missing source under one of these that is also under an index root
    # stays searchable instead of being held, and is not offered for purge.
    # Not an index root itself (#2833).
    retain_missing_dirs: Annotated[list[Path], APPEND] = Field(default_factory=list)
    supported_extensions: frozenset[str] = DEFAULT_SUPPORTED_EXTENSIONS
    max_chunk_tokens: int = 512
    # Opt-in exact ceiling, independent of the existing approximate packing goal.
    hard_max_chunk_tokens: int = Field(default=0, ge=0)
    index_masking_manifest_path: str = ""  # Exact-source, reviewed masking spans only
    chunk_input_prefix: str = ""
    chunk_tokenizer_path: str = ""  # local tokenizer.json matching the embedding model
    chunk_context_tokens: int = Field(default=512, ge=1)
    chunk_model_tokens: int = Field(default=8192, ge=1)
    enrich_chunk_context: bool = False
    # Opt-in Markdown code-fence enrichment: disabled by default so upgrades
    # incur zero re-embedding and keep minimal structured payloads unchanged.
    # When enabled, Markdown sections containing fenced code blocks record
    # ``" > ".join(heading_hierarchy)`` on line 1 of ``retrieval_context``
    # followed by normalized fence languages and extracted symbol cues.
    enrich_markdown_code_fences: bool = False
    min_chunk_tokens: int = 128
    # Soft goal for semantic packing: merge adjacent short siblings while
    # cur < target and combined <= max. Set to 0 to disable Pass 2 packing.
    target_chunk_tokens: int = 384
    chunk_overlap_tokens: int = 0
    structured_chunk_mode: str = "original"  # "original" or "recursive"
    paragraph_split_threshold: int = 800  # split long prose into paragraphs above this token count
    exclude_patterns: Annotated[list[str], APPEND] = Field(default_factory=list)
    # DEPRECATED: superseded by explicit ``mm init`` opt-in (provider memory dirs
    # are added directly to ``memory_dirs``). Kept as a one-shot migration trigger
    # for legacy installs — :func:`_migrate_auto_discover_once` discovers canonical
    # provider paths, appends them to ``memory_dirs``, then flips this flag to
    # False. Default stays True so existing users without an explicit value
    # still trigger migration on next startup. Will be removed in a future release.
    auto_discover: bool = True
    # When True, ``FileWatcher.start()`` walks each ``memory_dir`` once at
    # startup and indexes files the watchdog observer didn't see (the observer
    # only fires on change events from the moment it's scheduled, so files
    # that landed before start() — server was down, or the dir was newly
    # added to ``memory_dirs`` — would otherwise stay invisible).
    #
    # Default False (PR #295 lesson): an unconditional startup walk is
    # silently CPU-bound on first install — a multi-minute embed job blocks
    # the server while the user thinks it hung, the same failure mode that
    # killed the earlier startup-scan attempt. The ``mm init`` wizard's
    # opt-in ``_maybe_seed_initial_index`` is the user-driven path that
    # resolves the same gap with a visible progress bar and confirm prompt;
    # users who want the same backfill on every restart can flip this to
    # True explicitly. ``mm index <dir>`` and the web UI's per-dir Reindex
    # button cover ad-hoc indexing without flipping this — content-hash
    # dedup makes both paths idempotent.
    startup_backfill: bool = False
    # ``auto`` uses watchdog's polling backend on macOS.  Native FSEvents can
    # coalesce or miss short-lived edits on cloud-synchronised/project trees;
    # polling is slower but gives the indexer a reliable default there.  Other
    # platforms retain their native backend unless explicitly overridden.
    watcher_backend: Literal["auto", "native", "polling"] = "auto"
    # How often the polling backend rescans the watched roots; the native
    # backend ignores it.  Every pass walks and stats each root's whole tree,
    # in every server process that runs a watcher, so a longer interval
    # means fewer of those passes.  It also delays an edit made outside
    # memtomem: one that lands right after a pass waits the whole interval,
    # then ``watcher_debounce_ms``.  A file created and deleted between two
    # passes is never seen.  Read when an observer is built: a running MCP
    # server keeps the value it started with, and ``mm web`` stores an
    # edited value and uses it for the next observer it builds.
    watcher_poll_interval_ms: int = Field(default=10000, ge=100, le=60000)
    watcher_debounce_ms: int = Field(default=5000, ge=1, le=30000)
    watcher_max_wait_ms: int = Field(default=30000, ge=1, le=30000)

    # AI per-source summary (Source tab "✨ AI" preview). Disabled by default —
    # requires ``llm.enabled=true`` and a configured provider, and produces one
    # LLM call per indexed file on first run. Re-indexing skips unchanged files
    # via a content_hash signature, so steady-state cost is zero. Language drift
    # (e.g., ``summary_language="ko"`` after summaries were generated as ``"en"``)
    # is surfaced as an explicit opt-in banner in the Web UI rather than auto-
    # regenerating, since the bulk regen is the only place that would re-spend
    # the LLM budget without a content change.
    auto_summarize: bool = False
    # Output language for AI summaries — fixed string (e.g., ``"en"``, ``"ko"``)
    # rather than auto-detect to keep prompts cacheable and behaviour predictable
    # across mixed-language source corpora. Surfaced verbatim in the prompt
    # ("write the summary in <language>"); arbitrary ISO codes work.
    summary_language: str = "en"
    # Cap on bytes of source body sent to the LLM — protects against runaway
    # cost on huge files. The first ~5 chunks are joined and truncated to this
    # limit; larger documents still get a representative head-of-doc summary.
    summary_max_input_chars: int = 3000
    # Output token cap — 256 is comfortably above 2-3 sentence prose for both
    # English and Korean. Smaller values risk mid-sentence truncation.
    summary_max_tokens: int = 256
    # Extract entities (person/date/decision/action_item/technology/concept) for
    # every chunk the indexer writes, so ``chunk_entities`` is populated on a
    # default install and is rewritten — not just destroyed — when a file is
    # edited and re-indexed (#2145). On by default because this path is the
    # *regex* extractor (``tools.entity_extraction.extract_entities``): stdlib
    # ``re`` over the chunk body, no model load, no I/O, microseconds next to the
    # embedding call already happening on the same write. The LLM extractor stays
    # opt-in as the quality upgrade it already is, via
    # ``mem_entity_scan(overwrite=True)``. Turning this off keeps the table at
    # whatever a scan last left there.
    extract_entities: bool = True

    @field_validator("supported_extensions", mode="before")
    @classmethod
    def normalize_supported_extensions(cls, v: Any) -> Any:
        """Normalize extensions to lowercase ``'.ext'`` and drop reserved suffixes.

        Reserved internal suffixes (``.lock``, ``.tmp``, ``.bak``) are dropped
        with a ``logger.warning`` rather than raising ``ValidationError``, so a
        config file carrying one never causes the loader to discard the entire
        ``[indexing]`` section (including ``memory_dirs`` and
        ``exclude_patterns``). Explicit write rejection lives on
        ``FIELD_CONSTRAINTS["indexing.supported_extensions"]["write_validator"]``.
        A list left empty only by that drop falls back to the defaults; a list that
        was empty in the file stays empty.

        An object is refused: read as its keys, ``{"md": false}`` would turn
        ``.md`` on.
        """
        if v is None or isinstance(v, (str, bytes)):
            return v
        if isinstance(v, dict):
            raise ValueError("expected a list of extensions, got dict")
        try:
            items = list(v)
        except TypeError:
            return v
        kept: list[str] = []
        dropped: list[str] = []
        for item in items:
            if not isinstance(item, str):
                raise ValueError(f"extension must be a string, got {type(item).__name__}")
            norm = normalize_extension(item)
            if norm is None:
                continue
            if norm in NEVER_INDEX_EXTENSIONS:
                dropped.append(norm)
                continue
            kept.append(norm)
        # Only a list emptied by dropping reserved suffixes falls back to the
        # defaults. A list that was already empty stays empty, so directory scans
        # and watcher events admit no file, as before reserved suffixes were
        # filtered here.
        fell_back = bool(dropped) and not kept
        if dropped:
            key = frozenset(dropped) | ({"<fallback>"} if fell_back else set())
            if key not in _WARNED_DROPPED_EXTENSIONS:
                _WARNED_DROPPED_EXTENSIONS.add(key)
                import logging

                if fell_back:
                    logging.getLogger(__name__).warning(
                        "Ignoring reserved internal extension(s) in "
                        "indexing.supported_extensions: %s "
                        "(no valid extensions remained; falling back to defaults)",
                        ", ".join(sorted(set(dropped))),
                    )
                else:
                    logging.getLogger(__name__).warning(
                        "Ignoring reserved internal extension(s) in "
                        "indexing.supported_extensions: %s",
                        ", ".join(sorted(set(dropped))),
                    )
        if fell_back:
            return DEFAULT_SUPPORTED_EXTENSIONS
        return frozenset(kept)

    @field_validator(
        "max_chunk_tokens",
        "min_chunk_tokens",
        "target_chunk_tokens",
        "chunk_overlap_tokens",
        "paragraph_split_threshold",
        "summary_max_input_chars",
        "summary_max_tokens",
    )
    @classmethod
    def must_be_non_negative(cls, v: int, info: ValidationInfo) -> int:
        if v < 0:
            raise ValueError(f"{info.field_name} must be non-negative, got {v}")
        return v

    @model_validator(mode="after")
    def check_chunk_token_range(self) -> "IndexingConfig":
        if self.min_chunk_tokens > self.max_chunk_tokens:
            raise ValueError(
                f"min_chunk_tokens ({self.min_chunk_tokens}) must be "
                f"<= max_chunk_tokens ({self.max_chunk_tokens})"
            )
        if self.target_chunk_tokens > self.max_chunk_tokens:
            raise ValueError(
                f"target_chunk_tokens ({self.target_chunk_tokens}) must be "
                f"<= max_chunk_tokens ({self.max_chunk_tokens})"
            )
        if self.hard_max_chunk_tokens:
            if not self.chunk_tokenizer_path:
                raise ValueError("hard_max_chunk_tokens requires chunk_tokenizer_path")
            # The embedder is handed ``description + "\n\n" + body`` wrapped in
            # the tokenizer's special tokens, so body and context are not the
            # whole composed input. Reserving a small allowance here keeps a
            # configuration that passes validation from producing full-size
            # chunks the budget then refuses. The allowance is deliberately a
            # constant: this validator runs before any tokenizer is loaded (it
            # is what decides whether one is loadable at all), so the true
            # overhead is not knowable here. ``TokenBudget.describe`` trims
            # against the real composed count as the backstop; this reserve is
            # what keeps that backstop from having to fire on ordinary configs.
            if (
                self.hard_max_chunk_tokens + self.chunk_context_tokens + _COMPOSED_INPUT_RESERVE
                >= self.chunk_model_tokens
            ):
                raise ValueError("chunk model budget must exceed body plus context budgets")
        if self.enrich_chunk_context and not self.hard_max_chunk_tokens:
            raise ValueError("enrich_chunk_context requires a hard chunk budget")
        return self

    @model_validator(mode="after")
    def check_read_only_roots_disjoint(self) -> "IndexingConfig":
        """Refuse a ``read_only_memory_dirs`` entry that overlaps a writable root.

        This is a configuration check, not the enforcement mechanism — the
        distinction matters, because it was once the whole argument for
        guarding only the chunk-mutation surfaces and that argument was wrong:
        a writable root can hold a symlink into a protected one, so neither
        configured root contains the other and the write still lands in the
        protected tree. Every write target is checked directly now.

        What this still buys is a clear answer at load time. A directory listed
        as both writable and protected is a contradiction the user should hear
        about once, at startup, rather than as a stream of refused writes into
        a directory they also told memtomem to use.

        Nesting is rejected in *both* directions: a read-only root inside a
        writable one would be written through the parent, and a writable root
        inside a read-only one would punch a hole in the protected subtree.
        Use the indexer's root comparison, including alternate case spellings
        that the filesystem identifies as the same directory.
        """
        from memtomem.storage.sqlite_helpers import norm_dir_prefix, root_relative_path

        if not self.read_only_memory_dirs:
            return self
        for field in ("memory_dirs", "project_memory_dirs", "read_only_memory_dirs"):
            for d in getattr(self, field):
                expand_setting_path(f"indexing.{field} entry", d)
        writable = [(d, norm_dir_prefix(d)) for d in (*self.memory_dirs, *self.project_memory_dirs)]
        for ro in self.read_only_memory_dirs:
            ro_prefix = norm_dir_prefix(ro)
            for w, w_prefix in writable:
                if (
                    root_relative_path(ro_prefix, w_prefix) is not None
                    or root_relative_path(w_prefix, ro_prefix) is not None
                ):
                    raise ValueError(
                        f"read_only_memory_dirs entry {ro} overlaps the writable index root "
                        f"{w}. A read-only root must be disjoint from every entry in "
                        "memory_dirs and project_memory_dirs — otherwise a write routed "
                        "through the writable root would land under the read-only one."
                    )
        return self

    def all_index_roots(self) -> list[Path]:
        """Return every directory the indexer should treat as a root (ADR-0011).

        Single source of truth for "all index roots" — watcher, engine
        within-roots guard, exclusion match, and the Web sources status
        endpoint all consume this. Direct ``.memory_dirs`` access is
        reserved for the user-tier registry (wizard, Sources tab user-
        view, auto-discover migration); functional consumers that need
        to act on every indexable file go through this helper instead so
        a future scope addition does not fork the consumers.

        Includes ``read_only_memory_dirs``: those roots are indexed, watched
        and re-indexed exactly like writable ones — read-only constrains who
        may *rewrite* their files, not whether they are searchable. Consumers
        that care about the difference ask
        :meth:`~memtomem.indexing.engine.IndexEngine.is_read_only_source`.

        Entries are coerced to ``Path`` to honour the declared return
        type even when raw ``str`` values slipped past Pydantic via the
        non-validating ``setattr`` path in ``load_config_overrides`` —
        otherwise ``reindex_all`` blew up calling ``.expanduser()`` on
        the unwrapped JSON strings.
        """
        return [
            Path(d)
            for d in (*self.memory_dirs, *self.project_memory_dirs, *self.read_only_memory_dirs)
        ]


class DecayConfig(ConfigModel):
    enabled: bool = False
    half_life_days: float = 30.0
    exempt_code_chunks: bool = False

    @field_validator("half_life_days")
    @classmethod
    def must_be_positive(cls, v: float, info: ValidationInfo) -> float:
        if v <= 0:
            raise ValueError(f"{info.field_name} must be positive, got {v}")
        return v


class MMRConfig(ConfigModel):
    enabled: bool = False
    lambda_param: float = 0.7  # 0.0=diversity max, 1.0=relevance max

    @field_validator("lambda_param")
    @classmethod
    def must_be_in_range(cls, v: float) -> float:
        if not 0.0 <= v <= 1.0:
            raise ValueError("lambda_param must be between 0.0 and 1.0")
        return v


def _validated_max_boost(v: float, field_name: str = "max_boost") -> float:
    """Shared guard for every boost stage's ``max_boost``.

    ``NaN`` slips past a bare ``v < 1.0`` (every comparison against NaN is
    False) and then multiplies into every search score; ``inf`` passes the same
    way and makes the boosted scores unorderable and the quality-lab payload
    unserializable. Both are rejected before they can reach a ranking stage.
    """
    if not math.isfinite(v):
        raise ValueError(f"{field_name} must be a finite number")
    if v < 1.0:
        raise ValueError(f"{field_name} must be >= 1.0")
    return v


class AccessConfig(ConfigModel):
    enabled: bool = False
    max_boost: float = 1.5  # maximum score multiplier for highly accessed chunks

    @field_validator("max_boost")
    @classmethod
    def must_be_at_least_one(cls, v: float) -> float:
        return _validated_max_boost(v)


_NAMESPACE_MAX_LEN = 128
_ALLOWED_NS_PLACEHOLDERS: frozenset[str] = frozenset({"parent", "ancestor"})


class NamespacePolicyRule(ConfigModel):
    """Maps files matching a glob pattern to a namespace label.

    ``path_glob`` uses gitignore-style patterns (via ``pathspec.GitIgnoreSpec``).
    Leading ``~/`` is expanded at load time. Matching is case-insensitive and
    runs against the absolute resolved file path with any leading ``/``
    stripped — same semantics as ``IndexingConfig.exclude_patterns``.

    ``namespace`` supports two placeholders, both resolved against the matched
    file's path:

    - ``{parent}`` — the immediate parent folder name (equivalent to
      ``{ancestor:0}``).
    - ``{ancestor:N}`` — the folder name ``N`` levels above the immediate
      parent. ``N=0`` is the immediate parent; ``N=1`` is the grandparent,
      and so on. This lets rules for well-known memory_dir layouts (e.g.,
      ``~/.claude/projects/*/memory/**``) pick out the project id rather
      than the generic ``memory`` basename — see issue #296.

    Unknown placeholders, non-integer or negative ``ancestor`` specs are
    rejected at load time. If a placeholder would expand to an empty string
    (e.g., root of filesystem) or ``N`` exceeds the available ancestors, the
    rule is skipped at runtime and the next rule is tried.
    """

    path_glob: str
    namespace: str

    @field_validator("path_glob")
    @classmethod
    def _expand_and_validate_glob(cls, v: str) -> str:
        import pathspec
        from pathspec.patterns.gitwildmatch import GitWildMatchPatternError

        v = v.strip()
        if not v:
            raise ValueError("path_glob must be non-empty")
        if v == "~" or v.startswith("~/"):
            # ``as_posix()`` not ``str()``: ``pathspec.GitIgnoreSpec`` is the
            # downstream consumer (engine.py:_build_exclude_spec) and gitignore
            # patterns require ``/`` separators. On Windows ``str(Path(...))``
            # would emit backslashes, which pathspec treats as escape characters
            # and silently mismatches every file.
            v = Path(v).expanduser().as_posix()
        elif Path(v).is_absolute():
            # Same normalization for already-absolute paths supplied directly
            # (e.g. a config fragment that pre-expanded ``~/`` to ``C:\...``).
            # Without this, two fragments declaring the equivalent rule via
            # different forms (``~/foo`` and ``C:\Users\me\foo``) would dedupe
            # on POSIX but not on Windows, since ``_dedup_key`` hashes the raw
            # post-validator string.
            v = Path(v).as_posix()
        try:
            # Match engine.py:_build_exclude_spec, including case folding,
            # so accepted rules cannot fail later during engine construction.
            pathspec.GitIgnoreSpec.from_lines([v.lower()])
        except (GitWildMatchPatternError, re.error) as exc:
            raise ValueError(f"path_glob: {exc}") from exc
        return v

    @field_validator("namespace")
    @classmethod
    def _validate_namespace(cls, v: str) -> str:
        import string as _string

        v = v.strip()
        if not v:
            raise ValueError("namespace must be non-empty")
        if len(v) > _NAMESPACE_MAX_LEN:
            raise ValueError(f"namespace must be <= {_NAMESPACE_MAX_LEN} chars, got {len(v)}")
        for _lit, field_name, spec, _conv in _string.Formatter().parse(v):
            if field_name is None:
                continue
            if field_name not in _ALLOWED_NS_PLACEHOLDERS:
                raise ValueError(
                    f"unknown placeholder '{{{field_name}}}' in namespace; "
                    f"supported: {sorted(_ALLOWED_NS_PLACEHOLDERS)}"
                )
            if field_name == "parent" and spec:
                raise ValueError("{parent} does not accept a format spec; use {ancestor:N}")
            if field_name == "ancestor":
                if not spec:
                    raise ValueError("{ancestor} requires an integer index, e.g. {ancestor:1}")
                try:
                    n = int(spec)
                except ValueError as exc:
                    raise ValueError(
                        f"{{ancestor:{spec}}} index must be a non-negative integer"
                    ) from exc
                if n < 0:
                    raise ValueError(f"{{ancestor:{spec}}} index must be non-negative")
        if any(ord(c) < 32 for c in v):
            raise ValueError("namespace must not contain control characters")
        return v


class NamespaceConfig(ConfigModel):
    default_namespace: str = "default"
    enable_auto_ns: bool = False
    rules: Annotated[list[NamespacePolicyRule], APPEND] = Field(default_factory=list)


class RerankConfig(ConfigModel):
    """Cross-encoder reranker settings (Stage 3b in the search pipeline).

    Default is a lightweight English fastembed cross-encoder (~80 MB ONNX,
    local, no external service). For Korean/Chinese/Japanese/other
    non-English content set
    ``model="onnx-community/gte-multilingual-reranker-base"`` (341 MB). The
    English default is skipped for a query with letters from a non-Latin
    script, which keeps its fused order (``search/reranker/language.py``).

    Provider-specific model IDs:

    - ``fastembed``: fastembed catalog ID. Supported built-ins include
      ``Xenova/ms-marco-MiniLM-L-6-v2`` (EN, 80 MB),
      ``jinaai/jina-reranker-v2-base-multilingual`` (multilingual, 1.1 GB,
      CC-BY-NC-4.0 non-commercial license),
      ``jinaai/jina-reranker-v1-tiny-en`` (EN, 8K context). memtomem also
      registers ``onnx-community/gte-multilingual-reranker-base``
      (multilingual, 341 MB INT8; its base model is Apache-2.0, and the
      community export declares no license of its own) itself, so it needs
      no setup.
      Other ONNX exports can be registered via
      ``TextCrossEncoder.add_custom_model()`` before the server starts.
    - ``cohere``: Cohere Rerank API model (e.g. ``rerank-english-v3.0``,
      ``rerank-multilingual-v3.0``). Requires ``api_key``.
    - ``local``: sentence-transformers ``CrossEncoder`` model name (e.g.
      ``cross-encoder/ms-marco-MiniLM-L-6-v2``). Requires
      ``sentence-transformers`` to be installed separately; the
      ``fastembed`` provider is usually preferable.
    """

    enabled: bool = False
    provider: str = "fastembed"  # "cohere" | "local" | "fastembed"
    model: str = "Xenova/ms-marco-MiniLM-L-6-v2"
    api_key: str = ""

    # Hard wall-clock bound on one rerank call (Stage 3b). A hung provider
    # (stuck ONNX session, wedged HTTP connection) otherwise hangs the whole
    # search — the pipeline has no other bound on this await. On timeout the
    # pipeline falls back to the fused order, exactly as it does for a
    # provider error. A cold first call that is still *downloading* a model
    # can exceed this; the download thread keeps running, that one query
    # degrades to the fused order, and later queries rerank normally.
    timeout_s: float = 30.0

    # Candidate pool (Stage 3b oversample) — the reranker sees
    # ``max(top_k, min_pool, min(max_pool, int(oversample * top_k)))``
    # items (top_k = the response size), then returns up to top_k. Defaults give
    # the classic 2× oversample at top_k=10 (pool=20) while scaling with
    # larger requests. ``max_pool`` is the ceiling of the oversampled pool;
    # a larger top_k overrides it, so it no longer caps the response size.
    oversample: float = 2.0
    min_pool: int = 20
    max_pool: int = 200

    # Deprecated: superseded by oversample/min_pool/max_pool. Kept as a
    # field so legacy config.json and MEMTOMEM_RERANK__TOP_K env vars
    # still load without errors; ``_migrate_legacy_top_k`` rewrites it
    # to ``min_pool`` during validation. Slated for removal in a future release.
    top_k: int = 20

    @model_validator(mode="before")
    @classmethod
    def _migrate_legacy_top_k(cls, data: object) -> object:
        if not isinstance(data, dict) or "top_k" not in data:
            return data
        import warnings

        if "min_pool" in data:
            warnings.warn(
                "rerank.top_k is deprecated and is ignored when rerank.min_pool "
                "is set. Remove rerank.top_k from your config. "
                "(Slated for removal in a future release.)",
                DeprecationWarning,
                stacklevel=2,
            )
            data.pop("top_k")
        else:
            warnings.warn(
                "rerank.top_k is deprecated; migrating to rerank.min_pool. "
                "Use rerank.oversample + rerank.min_pool + rerank.max_pool to "
                "scale the reranker candidate pool with the request top_k. "
                "(Slated for removal in a future release.)",
                DeprecationWarning,
                stacklevel=2,
            )
            data["min_pool"] = data.pop("top_k")
        return data

    @field_validator("top_k", "min_pool", "max_pool")
    @classmethod
    def must_be_positive(cls, v: int, info: ValidationInfo) -> int:
        if v <= 0:
            raise ValueError(f"{info.field_name} must be positive, got {v}")
        return v

    @field_validator("oversample", "timeout_s")
    @classmethod
    def oversample_must_be_positive(cls, v: float, info: ValidationInfo) -> float:
        import math

        # ``isfinite`` matters for timeout_s: Infinity would silently defeat
        # the wall-clock bound and NaN makes every comparison false.
        if not math.isfinite(v) or v <= 0:
            raise ValueError(f"{info.field_name} must be positive, got {v}")
        return v

    @model_validator(mode="after")
    def _check_pool_bounds(self) -> "RerankConfig":
        if self.max_pool < self.min_pool:
            raise ValueError(
                f"rerank.max_pool ({self.max_pool}) must be >= rerank.min_pool ({self.min_pool})"
            )
        return self


class QueryExpansionConfig(ConfigModel):
    enabled: bool = False
    max_terms: int = 3
    strategy: str = "tags"  # "tags" | "headings" | "both" | "llm"

    @field_validator("strategy")
    @classmethod
    def valid_strategy(cls, v: str) -> str:
        if v not in ("tags", "headings", "both", "llm"):
            raise ValueError("strategy must be 'tags', 'headings', 'both', or 'llm'")
        return v


class ImportanceConfig(ConfigModel):
    enabled: bool = False
    max_boost: float = 1.5
    weights: Annotated[list[float], REPLACE] = Field(default_factory=lambda: [0.3, 0.2, 0.3, 0.2])

    @field_validator("max_boost")
    @classmethod
    def must_be_at_least_one(cls, v: float) -> float:
        return _validated_max_boost(v)


class EntityBoostConfig(ConfigModel):
    """Stage-7b entity-match boost (see ``search/entity_boost.py``).

    Like ``access`` / ``importance`` this section is deliberately absent from
    ``MUTABLE_FIELDS`` — changing a ranking stage takes a restart, not a live
    ``mm config set``.
    """

    enabled: bool = False
    max_boost: float = 1.5
    # Types extracted from the *query*. Conservative default: the
    # decision/action_item regexes are line-anchored patterns that never fire on
    # a short query, and ``concept`` needs literal quotes (BM25 already handles
    # those well).
    query_entity_types: Annotated[list[str], REPLACE] = Field(
        default_factory=lambda: ["technology", "person", "date"]
    )
    # Coarse floor on stored confidence. Not calibrated across the corpus —
    # regex values are hardcoded per pattern and LLM values are model-supplied —
    # so it filters classes of row (0.6 drops PascalCase technology guesses),
    # it does not rank.
    min_confidence: float = 0.0
    # Opt-in code-symbol boost (Stage 7b): boosts code/fenced-code chunks whose
    # defined or referenced identifiers match code symbols in the query.
    symbol_boost_enabled: bool = False
    symbol_max_boost: float = 1.35

    @field_validator("max_boost", "symbol_max_boost")
    @classmethod
    def must_be_at_least_one(cls, v: float, info: ValidationInfo) -> float:
        return _validated_max_boost(v, info.field_name or "max_boost")

    @field_validator("query_entity_types")
    @classmethod
    def valid_entity_types(cls, v: list[str]) -> list[str]:
        from memtomem.tools.entity_extraction import _VALID_ENTITY_TYPES

        if not v:
            raise ValueError("query_entity_types must not be empty")
        if set(v) - set(_VALID_ENTITY_TYPES):
            # Names the vocabulary, never the rejected input: retrieval-profile
            # documents route their rejection messages to users, and that
            # boundary's contract is that no submitted value is echoed back.
            raise ValueError(
                f"query_entity_types entries must be one of: "
                f"{', '.join(sorted(_VALID_ENTITY_TYPES))}"
            )
        # Canonicalized to sorted-unique: extraction consumes this as a set, so
        # order and repeats cannot change retrieval — but the raw list reaches
        # the profile fingerprint, where they would read as a ranking change.
        return sorted(set(v))

    @field_validator("min_confidence")
    @classmethod
    def confidence_in_range(cls, v: float) -> float:
        if not 0.0 <= v <= 1.0:
            raise ValueError("min_confidence must be between 0.0 and 1.0")
        return v


class WebhookConfig(ConfigModel):
    enabled: bool = False
    url: str = ""
    events: Annotated[list[str], APPEND] = Field(
        default_factory=lambda: ["add", "delete", "search"]
    )
    secret: str = ""
    timeout_seconds: float = 10.0
    # Deliver to a receiver on this machine or LAN. Off, the URL's host must
    # not resolve to a private, loopback, link-local or reserved address —
    # checked where the socket opens, not only at startup (#2728).
    allow_private_hosts: bool = False
    # Explicit forward proxy (``http://`` or ``https://``). Webhooks never
    # use an ambient ``HTTP(S)_PROXY``; with a proxy set, the proxy connects
    # to the receiver and the address policy is the proxy's to enforce.
    proxy: str = ""


class ConsolidationScheduleConfig(ConfigModel):
    enabled: bool = False
    interval_hours: float = 24.0
    min_group_size: int = 3
    max_groups: int = 10


class WarmupConfig(ConfigModel):
    """Opt-in eager model loading at MCP server start (#1621).

    Default off: handshake-only sessions stay fully lazy (#399 — no
    storage open, no model import). When enabled, ``app_lifespan``
    spawns a background task that runs the full component init and
    pre-loads the local embedder/reranker models, so the first query
    after server start doesn't pay the model download/load cost.
    Remote providers (ollama, openai, cohere) are skipped — they have
    no local model to preload. Startup-only; not runtime-mutable.
    """

    enabled: bool = False


class PolicyConfig(ConfigModel):
    """Memory lifecycle policies."""

    enabled: bool = False
    scheduler_interval_minutes: float = 60.0
    max_actions_per_run: int = 100


MAX_CONTEXT_WINDOW_CHUNKS = 10  # max ±N adjacent chunks around each hit


class ContextWindowConfig(ConfigModel):
    """Context window expansion for search results (small-to-big retrieval)."""

    enabled: bool = False
    window_size: int = 2  # ±N adjacent chunks

    @field_validator("window_size")
    @classmethod
    def must_be_in_range(cls, v: int) -> int:
        if not 0 <= v <= MAX_CONTEXT_WINDOW_CHUNKS:
            raise ValueError(f"window_size must be 0-{MAX_CONTEXT_WINDOW_CHUNKS}")
        return v


class HealthWatchdogConfig(ConfigModel):
    """Periodic health monitoring and auto-maintenance."""

    enabled: bool = False
    heartbeat_interval_seconds: float = 60.0
    diagnostic_interval_seconds: float = 300.0
    deep_interval_seconds: float = 3600.0
    max_snapshots: int = 1000
    orphan_cleanup_threshold: int = 10
    auto_maintenance: bool = True


class SchedulerConfig(ConfigModel):
    """Cron scheduler for memory lifecycle jobs (P2 Phase A).

    Dispatch cadence is the health watchdog loop — this config has no
    own tick interval. Both ``scheduler.enabled`` AND
    ``health_watchdog.enabled`` must be true for schedules to fire; the
    watchdog gate wins because the dispatcher rides its loop.

    Phase A is UTC-only: ``default_timezone`` is accepted but only the
    value ``"utc"`` is honored. Other values log a warning at startup
    and fall back to UTC. Per-schedule timezone overrides are deferred
    to Phase C (RFC Open-Q-1).
    """

    enabled: bool = False
    max_concurrent_jobs: int = 1
    default_timezone: str = "utc"
    runner_timeout_seconds: float = 300.0

    @field_validator("max_concurrent_jobs")
    @classmethod
    def _max_concurrent_positive(cls, v: int, info: ValidationInfo) -> int:
        if v < 1:
            raise ValueError(f"{info.field_name} must be >= 1, got {v}")
        return v

    @field_validator("runner_timeout_seconds")
    @classmethod
    def _runner_timeout_positive(cls, v: float, info: ValidationInfo) -> float:
        if v <= 0:
            raise ValueError(f"{info.field_name} must be positive, got {v}")
        return v


class LLMConfig(ConfigModel):
    enabled: bool = False
    provider: str = "ollama"
    model: str = ""  # empty = provider-specific default resolved in factory
    base_url: str = "http://localhost:11434"
    api_key: str = ""
    max_tokens: int = 1024
    timeout: float = 60.0

    @field_validator("max_tokens")
    @classmethod
    def max_tokens_positive(cls, v: int, info: ValidationInfo) -> int:
        if v <= 0:
            raise ValueError(f"{info.field_name} must be positive, got {v}")
        return v

    @field_validator("timeout")
    @classmethod
    def timeout_positive(cls, v: float, info: ValidationInfo) -> float:
        if v <= 0:
            raise ValueError(f"{info.field_name} must be positive, got {v}")
        return v


class SessionSummaryConfig(ConfigModel):
    """Auto LLM summary on ``mem_session_end`` (RFC P1 Phase B).

    When ``auto`` is True and the closing session has at least
    ``min_chunks`` recorded write chunks, the server generates an LLM
    summary and Phase A's persistence helper promotes it to
    ``archive:session:<id>``. Unmarked or incomplete sessions retain the
    legacy namespace/time-window selection. Sessions whose serialized
    chunk body would exceed ``max_input_chars`` are skipped (the caller
    can pass an explicit ``summary=`` instead).
    """

    auto: bool = True
    min_chunks: int = 5
    max_summary_tokens: int = 500
    max_input_chars: int = 60_000
    # Cap on ``chunk_links`` rows written from the summary chunk back
    # to the source chunks it summarized (RFC Open-Question-1). Long
    # sessions otherwise emit one row per chunk; we keep the newest
    # ``max_summary_links`` (chunks arrive newest first, tail dropped).
    max_summary_links: int = 50
    # Phase C — Stage-1 query-expansion enrichment. After standard
    # expansion, the pipeline runs a small lookup against
    # ``archive:session:*`` and, for any summary chunk scoring above
    # ``expansion_score_threshold``, follows ``chunk_links`` of type
    # ``summarizes`` back to the source files of the summarized session.
    # Those files become a "rescue leg" — a parallel BM25+dense retrieval
    # restricted to those source paths and merged into RRF as a third
    # input list weighted by ``expansion_rescue_weight``. This brings
    # past-session chunks into ranking contention without changing the
    # storage primitive signatures.
    expansion_lookup_top_k: int = 3
    expansion_score_threshold: float = 0.3
    expansion_rescue_weight: float = 0.5

    @field_validator("min_chunks")
    @classmethod
    def min_chunks_positive(cls, v: int, info: ValidationInfo) -> int:
        if v <= 0:
            raise ValueError(f"{info.field_name} must be positive, got {v}")
        return v

    @field_validator(
        "max_summary_tokens",
        "max_input_chars",
        "max_summary_links",
        "expansion_lookup_top_k",
    )
    @classmethod
    def positive_int(cls, v: int, info: ValidationInfo) -> int:
        if v <= 0:
            raise ValueError(f"{info.field_name} must be positive, got {v}")
        return v

    @field_validator("expansion_score_threshold", "expansion_rescue_weight")
    @classmethod
    def non_negative_float(cls, v: float, info: ValidationInfo) -> float:
        if v < 0:
            raise ValueError(f"{info.field_name} must be non-negative, got {v}")
        return v


TargetScope = Literal["user", "project_shared", "project_local"]


class HooksConfig(ConfigModel):
    """Settings-hooks fan-out scope (ADR-0010 §3).

    ``target_scope`` selects where memtomem-managed Claude Code hooks land:
    user-tier (``~/.claude/settings.json``), project-shared
    (``<project>/.claude/settings.json``), or project-local
    (``<project>/.claude/settings.local.json``). v1 default is ``user`` for
    zero behavior change; the default-flip trigger lives in ADR-0010 §5.
    """

    target_scope: TargetScope = "user"


class ContextGatewayConfig(ConfigModel):
    """Settings for the multi-project context UI (skills / commands / agents).

    See ``memtomem-docs/memtomem/planning/multi-project-context-ui-rfc.md`` —
    PR2 lands the read-only fields (``known_projects_path``,
    ``experimental_claude_projects_scan``).
    """

    # Where ``Add Project`` registrations are persisted. Sibling to the
    # mem2mem config home so any installed user already has the parent.
    known_projects_path: Path = Path("~/.memtomem/known_projects.json")
    # Opt-in reverse-decode of ``~/.claude/projects/<encoded>`` directory
    # names. Off by default — the encoding is fragile around dash-containing
    # paths, so this is gated behind explicit consent (RFC §Decision 2). When
    # True the scan is *unfiltered* (the legacy escape hatch).
    experimental_claude_projects_scan: bool = False
    # Filtered auto-display of ~/.claude/projects/ scan candidates: surfaces a
    # discovered project only when its root carries a recognized runtime marker
    # (.claude/.gemini/.codex/.agents/.kimi/.memtomem). On by default — this is
    # the auto-display source. Independent of experimental_claude_projects_scan
    # (which, when True, widens the same scan to unfiltered candidates). Added
    # as a new field rather than flipping the experimental flag so no env var
    # name changes (no validation_alias infra) and the unfiltered default is
    # untouched.
    auto_display_configured_projects: bool = True


class MaintenanceConfig(ConfigModel):
    """Settings for the maintenance scans (``mem_dedup_scan`` and its siblings)."""

    # Off by default and outside ``MUTABLE_FIELDS``: it is set in ``config.json``
    # or the environment, not by ``mem_config``. When true, ``mem_dedup_scan``
    # prints the stored evidence for each member of a candidate pair (heading,
    # namespace, scope, tags, validity, position in the source, relations and
    # links) and the fields the two members differ on. The scan itself, its
    # ordering and what it selects are unchanged; the output is about three
    # times as long.
    experimental_duplicate_brief: bool = False


class MemoryConfig(ConfigModel):
    """Settings for the entries memtomem writes."""

    # Who a write to a repository that keeps one file per entry is tagged as
    # (``author:<value>``, ADR-0051). Empty, the default, takes ``git config
    # user.name`` in that repository. Outside ``MUTABLE_FIELDS``: it names the
    # person whose machine this is, so it is set in ``config.json`` or the
    # environment, not by a tool call.
    author: str = ""


class SessionTraceConfig(ConfigModel):
    """Configuration for session command execution tracing."""

    enabled: bool = False
    jsonl_enabled: bool = True
    jsonl_path: Path = Path("~/.memtomem/traces/session-traces.jsonl")
    langfuse_enabled: bool = False
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""
    langfuse_host: str = ""
    sampling_rate: float = Field(default=1.0, ge=0.0, le=1.0)
    payload_mode: Literal["metadata", "redacted", "full"] = "metadata"
    max_payload_chars: int = Field(default=10000, gt=0)

    @model_validator(mode="after")
    def _require_keys_when_enabled(self) -> "SessionTraceConfig":
        if (
            self.enabled
            and self.langfuse_enabled
            and not (self.langfuse_public_key and self.langfuse_secret_key)
            # Deliberate, narrow exception to the MEMTOMEM_-only env surface
            # (#1522): the Langfuse SDK's own documented variables count as
            # credentials, so a standard Langfuse env setup keeps working.
            # ``get_langfuse_client`` omits kwargs for empty fields and lets
            # the SDK read these itself — the values are never copied into
            # the config object, so they cannot leak into ``config.json``
            # or any config-display surface. Credentials only: activation
            # still requires the explicit ``langfuse_enabled`` opt-in above;
            # ``LANGFUSE_ENABLED`` alone can never turn tracing on.
            and not (
                os.environ.get("LANGFUSE_PUBLIC_KEY") and os.environ.get("LANGFUSE_SECRET_KEY")
            )
        ):
            raise ValueError(
                "SessionTraceConfig.langfuse_enabled=true requires langfuse_public_key and "
                "langfuse_secret_key — set them in config "
                "(MEMTOMEM_SESSION_TRACE__LANGFUSE_PUBLIC_KEY / "
                "MEMTOMEM_SESSION_TRACE__LANGFUSE_SECRET_KEY) or export the Langfuse SDK's "
                "LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY."
            )
        return self

    @model_validator(mode="after")
    def _require_langfuse_package_when_enabled(self) -> "SessionTraceConfig":
        if self.enabled and self.langfuse_enabled:
            from importlib.util import find_spec

            if find_spec("langfuse") is None:
                raise ValueError(
                    "SessionTraceConfig.langfuse_enabled=true but the 'langfuse' package is not "
                    "installed. Install the langfuse extra "
                    "(e.g. `pip install 'memtomem[langfuse]'`)."
                )
        return self


class Mem2MemConfig(BaseSettings):
    model_config = SettingsConfigDict(
        hide_input_in_errors=True,
        env_prefix="MEMTOMEM_",
        env_nested_delimiter="__",
        extra="ignore",
    )

    embedding: EmbeddingConfig = Field(default_factory=EmbeddingConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    search: SearchConfig = Field(default_factory=SearchConfig)
    indexing: IndexingConfig = Field(default_factory=IndexingConfig)
    decay: DecayConfig = Field(default_factory=DecayConfig)
    mmr: MMRConfig = Field(default_factory=MMRConfig)
    access: AccessConfig = Field(default_factory=AccessConfig)
    namespace: NamespaceConfig = Field(default_factory=NamespaceConfig)
    rerank: RerankConfig = Field(default_factory=RerankConfig)
    query_expansion: QueryExpansionConfig = Field(default_factory=QueryExpansionConfig)
    importance: ImportanceConfig = Field(default_factory=ImportanceConfig)
    entity_boost: EntityBoostConfig = Field(default_factory=EntityBoostConfig)
    webhook: WebhookConfig = Field(default_factory=WebhookConfig)
    consolidation_schedule: ConsolidationScheduleConfig = Field(
        default_factory=ConsolidationScheduleConfig
    )
    warmup: WarmupConfig = Field(default_factory=WarmupConfig)
    policy: PolicyConfig = Field(default_factory=PolicyConfig)
    context_window: ContextWindowConfig = Field(default_factory=ContextWindowConfig)
    health_watchdog: HealthWatchdogConfig = Field(default_factory=HealthWatchdogConfig)
    scheduler: SchedulerConfig = Field(default_factory=SchedulerConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    session_summary: SessionSummaryConfig = Field(default_factory=SessionSummaryConfig)
    context_gateway: ContextGatewayConfig = Field(default_factory=ContextGatewayConfig)
    hooks: HooksConfig = Field(default_factory=HooksConfig)
    maintenance: MaintenanceConfig = Field(default_factory=MaintenanceConfig)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    session_trace: SessionTraceConfig = Field(default_factory=SessionTraceConfig)

    # Sections the loaders read, rejected and therefore ignored (#2385 item 3).
    # A private attribute rather than a field: it is a record of *this load*,
    # not configuration, so it must stay out of ``model_dump`` — which is what
    # ``mm config show`` renders and what the quality profiles round-trip —
    # while still travelling with the object to every consumer
    # (``app.state.config``, ``AppContext.config``, ``Components.config``)
    # without new plumbing. The other two surfaces that must not see it are
    # already safe by their own construction rather than by this choice:
    # ``save_config_overrides`` reads an allowlist of ``MUTABLE_FIELDS`` with
    # ``getattr`` and merges that into the existing file, and
    # ``current_signature`` stats paths without reading any config object.
    # Pydantic deep-copies private attributes on ``model_copy``, and the
    # hot-reload swap is plain assignment, so both preserve it. The one path
    # that loses it rebuilds a config from a dump (``quality/profiles.py``);
    # nothing reads diagnostics off that transient stack.
    _load_diagnostics: list[ConfigLoadDiagnostic] = PrivateAttr(default_factory=list)
    _override_sets_memory_dirs: bool = PrivateAttr(default=False)
    # ``memory_dirs`` as a deferred ``auto_discover`` migration left it in memory.
    _deferred_memory_dirs: tuple[Path, ...] | None = PrivateAttr(default=None)
    # mtime of the ``config.json`` that this load's ``auto_discover`` migration wrote.
    _migration_mtime_ns: int | None = PrivateAttr(default=None)

    @property
    def load_diagnostics(self) -> tuple[ConfigLoadDiagnostic, ...]:
        """Sections and files that could not be used while loading, in load order."""
        return tuple(self._load_diagnostics)

    @model_validator(mode="after")
    def model_chunk_defaults(self) -> "Mem2MemConfig":
        from memtomem.embedding.profiles import apply_e5_defaults

        apply_e5_defaults(self)
        return self

    @classmethod
    def without_environment(cls, **data: Any) -> "Mem2MemConfig":
        """A config built from ``data`` alone: no ``MEMTOMEM_*`` variables.

        ``Mem2MemConfig()`` and ``Mem2MemConfig.model_validate`` both fill any
        setting the given values leave out from the process environment
        (pydantic-settings reads ``MEMTOMEM_*`` in either path; explicit values
        still win), and ``model_construct`` skips every validator. A host that embeds memtomem beside its own configuration
        (ADR-0042) needs the third option: the given values, fully validated,
        and nothing from the operator's shell.

        The guarantee covers the ``MEMTOMEM_*`` settings sources only. The
        Langfuse validator still reads ``LANGFUSE_PUBLIC_KEY`` and
        ``LANGFUSE_SECRET_KEY`` from the environment when tracing is enabled
        without explicit keys, as it does for every constructor.

        The instance is a module-level subclass of ``Mem2MemConfig`` (so it
        pickles) and passes ``isinstance`` checks; its ``repr`` names
        ``ExplicitMem2MemConfig``.
        """
        return ExplicitMem2MemConfig(**data)

    @classmethod
    def from_environment(cls, environ: Mapping[str, str]) -> "Mem2MemConfig":
        """``Mem2MemConfig()`` as it would be built with *environ* as the environment.

        For a caller that asks how a config would load under other variables
        than the process has. ``os.environ`` is not changed. As with
        :meth:`without_environment`, this covers the ``MEMTOMEM_*`` settings
        only, and the instance is an ``ExplicitMem2MemConfig``.
        """
        return ExplicitMem2MemConfig(**_MappingEnvSource(cls, environ)())


class _MappingEnvSource(EnvSettingsSource):
    """The environment settings source, reading a given mapping."""

    def __init__(self, settings_cls: type[BaseSettings], environ: Mapping[str, str]) -> None:
        self._environ = environ
        super().__init__(settings_cls)

    def _load_env_vars(self) -> Mapping[str, str | None]:
        # Names are matched in lower case, and a later spelling replaces an
        # earlier one, as for the process environment.
        return {name.lower(): value for name, value in self._environ.items()}


class ExplicitMem2MemConfig(Mem2MemConfig):
    """:meth:`Mem2MemConfig.without_environment`'s concrete type.

    pydantic-settings chooses its value sources per class, so skipping the
    environment needs a class whose sources are the init values alone. It is
    module-level, not created inside the classmethod, so instances pickle.
    """

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls,
        init_settings,
        env_settings,
        dotenv_settings,
        file_secret_settings,
    ):
        return (init_settings,)


# ---------------------------------------------------------------------------
# Canonical mutable-field definitions and validation
# ---------------------------------------------------------------------------
# Single source of truth for which config fields can be modified at runtime
# via CLI (``mm config set``), Web UI (``PATCH /api/config``), and MCP
# (``mem_config``).  All three paths import from here.


_VALID_EXTENSION_RE = re.compile(r"^\.[a-z0-9_+-]+$")


def _validate_supported_extensions_write(value: object) -> None:
    """Reject empty, malformed, or reserved internal extensions on write surfaces.

    Shared by ``PATCH /api/config``, ``mm config set``, and MCP ``mem_config``
    via ``FIELD_CONSTRAINTS["indexing.supported_extensions"]["write_validator"]``.
    Normalizes entries in place to sorted lowercase ``'.ext'`` strings so every
    write surface persists canonical values.
    """
    if not isinstance(value, list):
        raise ValueError("supported_extensions must be a list of extension strings")
    normalized: list[str] = []
    seen: set[str] = set()
    reserved: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise ValueError(f"extension must be a string, got {type(item).__name__}")
        norm = normalize_extension(item)
        if norm is None:
            raise ValueError(f"invalid empty extension: {item!r}")
        if not _VALID_EXTENSION_RE.fullmatch(norm):
            raise ValueError(
                f"invalid extension {item!r}: expected a single suffix like '.py' or '.go'"
            )
        if norm in NEVER_INDEX_EXTENSIONS:
            reserved.append(norm)
            continue
        if norm not in seen:
            seen.add(norm)
            normalized.append(norm)
    if reserved:
        joined = ", ".join(sorted(set(reserved)))
        raise ValueError(f"reserved internal extension(s) cannot be indexed: {joined}")
    if not normalized:
        raise ValueError("at least one extension is required")
    value[:] = sorted(normalized)


def _validate_finite_write(value: object) -> None:
    """Refuse infinity and NaN, which ``config.json`` cannot hold (#4462)."""
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("must be a finite number")


def _validate_exclude_patterns(value: object) -> None:
    """Reject empty strings, duplicates, and malformed pathspec patterns.

    ``pathspec.GitIgnoreSpec.from_lines`` raises ``GitIgnorePatternError`` on
    patterns like ``!`` or ``\\`` that would otherwise only surface at indexing
    time. Run the same parse eagerly so CLI/MCP/web all fail fast with the
    parser error instead of silently accepting bad input.
    """
    import pathspec
    from pathspec.patterns.gitwildmatch import GitWildMatchPatternError

    if not isinstance(value, list):
        raise ValueError("exclude_patterns must be a list")

    seen: set[str] = set()
    for idx, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"exclude_patterns[{idx}]: empty pattern")
        if item in seen:
            raise ValueError(f"exclude_patterns[{idx}]: duplicate pattern {item!r}")
        seen.add(item)
        try:
            pathspec.GitIgnoreSpec.from_lines([item.lower()])
        except GitWildMatchPatternError as exc:
            raise ValueError(f"exclude_patterns[{idx}]: {exc}") from exc


def validate_default_namespace_write(value: object) -> None:
    """Refuse a new ``default_namespace`` a search could not find by name.

    The stock ``"default"`` passes. Write-only (see ``coerce_and_validate``'s
    ``for_write``): a value already in a config file still loads, and the
    indexer skips it at resolution time instead (#2946).
    """
    if value == "default":
        return
    try:
        validate_writable_namespace(value)
    except InvalidNameError as exc:
        raise ValueError(str(exc)) from exc


def _validate_rules_write(value: object) -> None:
    """Refuse a rule whose namespace template cannot produce a findable name.

    Each placeholder is replaced by a neutral segment (``x``) and the result
    goes through :func:`validate_writable_namespace`, so the literal text of
    the template is what is judged: ``a,b`` or ``{parent},x`` is refused,
    ``claude:{parent}`` is not. Write-only, like the default's check.
    """
    import string as _string

    if not isinstance(value, list):
        return
    for idx, rule in enumerate(value):
        template = getattr(rule, "namespace", None)
        if not isinstance(template, str):
            continue
        sample = "".join(
            literal + ("x" if field is not None else "")
            for literal, field, _spec, _conv in _string.Formatter().parse(template)
        )
        try:
            validate_writable_namespace(sample)
        except InvalidNameError as exc:
            raise ValueError(f"item[{idx}] namespace {template!r}: {exc}") from exc


def _validate_rrf_weights(value: object) -> None:
    """Reject an RRF weight pair fusion cannot honor (#2094).

    Shared by the mutation surfaces (``mm config set``, the web PATCH, the
    MCP config tool — all funnel through ``coerce_and_validate``), the disk
    load path (invalid → warn + keep default), and ``SearchConfig``'s own
    field validator. The rules mirror the request boundary
    (``services.search_service.rrf_weights_from``): each weight finite and
    ``>= 0``, and at least one leg positive — an all-zero pair disables
    every leg (#2092) and is meaningless as a standing configuration.
    """

    if not isinstance(value, list):
        raise ValueError("rrf_weights must be a list")
    if len(value) != 2:
        raise ValueError(f"rrf_weights must have exactly 2 entries, got {len(value)}")
    for idx, item in enumerate(value):
        if not isinstance(item, (int, float)) or isinstance(item, bool):
            raise ValueError(f"rrf_weights[{idx}]: must be a number")
        try:
            finite = math.isfinite(item)
        except OverflowError:
            finite = False
        if not finite:
            raise ValueError(f"rrf_weights[{idx}]: must be a finite number, got {item}")
        if item < 0:
            raise ValueError(f"rrf_weights[{idx}]: must be >= 0, got {item}")
    if not any(value):
        raise ValueError("rrf_weights cannot both be zero — at least one leg must carry weight")


MUTABLE_FIELDS: dict[str, set[str]] = {
    "search": {
        "default_top_k",
        "bm25_candidates",
        "dense_candidates",
        "rrf_k",
        "enable_bm25",
        "enable_dense",
        "tokenizer",
        "rrf_weights",
    },
    "indexing": {
        "max_chunk_tokens",
        "min_chunk_tokens",
        "target_chunk_tokens",
        "chunk_overlap_tokens",
        "structured_chunk_mode",
        "exclude_patterns",
        "auto_discover",
        "supported_extensions",
        "auto_summarize",
        "summary_language",
        "summary_max_input_chars",
        "summary_max_tokens",
        "extract_entities",
    },
    "embedding": {"batch_size", "onnx_batch_size", "progress_threshold"},
    "decay": {"enabled", "half_life_days"},
    "mmr": {"enabled", "lambda_param"},
    "namespace": {"default_namespace", "enable_auto_ns", "rules"},
    # Runtime-mutable via ``PATCH /api/config``: only the pool-sizing knobs
    # plus the on/off toggle. ``provider``/``model``/``api_key`` are kept
    # off the PATCH surface because a credential or backend swap should
    # carry intent (and the live reranker instance is otherwise cached on
    # startup). Disk hot-reload (``apply_runtime_config_changes`` →
    # ``_sync_reranker`` in ``web/hot_reload.py``) *does* rebuild the live
    # reranker on any field change, since editing the YAML already implies
    # operator intent — so the asymmetry is by design.
    "rerank": {"enabled", "oversample", "min_pool", "max_pool"},
    "hooks": {"target_scope"},
    "session_trace": {
        "enabled",
        "jsonl_enabled",
        "jsonl_path",
        "langfuse_enabled",
        "langfuse_public_key",
        "langfuse_secret_key",
        "langfuse_host",
        "sampling_rate",
        "payload_mode",
        "max_payload_chars",
    },
}

FIELD_CONSTRAINTS: dict[str, dict] = {
    "search.default_top_k": {"type": int, "min": 1, "max": 500},
    "search.bm25_candidates": {"type": int, "min": 1, "max": 1000},
    "search.dense_candidates": {"type": int, "min": 1, "max": 1000},
    "search.rrf_k": {"type": int, "min": 1, "max": 1000},
    "search.enable_bm25": {"type": bool},
    "search.enable_dense": {"type": bool},
    "search.tokenizer": {"type": str, "allowed": {"unicode61", "kiwipiepy"}},
    "indexing.max_chunk_tokens": {"type": int, "min": 64, "max": 8192},
    "indexing.min_chunk_tokens": {"type": int, "min": 0, "max": 256},
    "indexing.target_chunk_tokens": {"type": int, "min": 0, "max": 8192},
    "indexing.chunk_overlap_tokens": {"type": int, "min": 0, "max": 512},
    "indexing.structured_chunk_mode": {"type": str, "allowed": {"original", "recursive"}},
    "indexing.exclude_patterns": {
        "type": list,
        "item_type": str,
        "validator": _validate_exclude_patterns,
    },
    "indexing.supported_extensions": {
        "type": list,
        "item_type": str,
        "write_validator": _validate_supported_extensions_write,
        # config.json saved this frozenset field as its repr before
        # ``_json_default`` handled sets; only the file loader reads that shape.
        "reads_saved_set_repr": True,
    },
    "indexing.auto_discover": {"type": bool},
    "indexing.auto_summarize": {"type": bool},
    "indexing.summary_language": {"type": str},
    "indexing.summary_max_input_chars": {"type": int, "min": 200, "max": 50000},
    "indexing.summary_max_tokens": {"type": int, "min": 32, "max": 2048},
    "indexing.extract_entities": {"type": bool},
    "embedding.batch_size": {"type": int, "min": 1, "max": 1024},
    "embedding.onnx_batch_size": {"type": int, "min": 1, "max": 256},
    "embedding.progress_threshold": {"type": int, "min": 0, "max": 100000},
    "decay.enabled": {"type": bool},
    "decay.half_life_days": {
        "type": float,
        "min": 0.1,
        "write_validator": _validate_finite_write,
    },
    "mmr.enabled": {"type": bool},
    "mmr.lambda_param": {"type": float, "min": 0.0, "max": 1.0},
    "search.rrf_weights": {
        "type": list,
        "item_type": float,
        "length": 2,
        "validator": _validate_rrf_weights,
    },
    "namespace.default_namespace": {
        "type": str,
        "write_validator": validate_default_namespace_write,
    },
    "namespace.enable_auto_ns": {"type": bool},
    "namespace.rules": {
        "type": list,
        "item_type": NamespacePolicyRule,
        "write_validator": _validate_rules_write,
    },
    "rerank.enabled": {"type": bool},
    "rerank.oversample": {"type": float, "min": 0.1, "max": 10.0},
    "rerank.min_pool": {"type": int, "min": 1, "max": 1000},
    "rerank.max_pool": {"type": int, "min": 1, "max": 1000},
    "hooks.target_scope": {"type": str, "allowed": set(get_args(TargetScope))},
    "session_trace.enabled": {"type": bool},
    "session_trace.jsonl_enabled": {"type": bool},
    "session_trace.jsonl_path": {"type": str},
    "session_trace.langfuse_enabled": {"type": bool},
    "session_trace.langfuse_public_key": {"type": str, "write_validator": refuse_masked},
    "session_trace.langfuse_secret_key": {"type": str, "write_validator": refuse_masked},
    "session_trace.langfuse_host": {"type": str, "write_validator": refuse_masked},
    "session_trace.sampling_rate": {"type": float, "min": 0.0, "max": 1.0},
    "session_trace.payload_mode": {"type": str, "allowed": {"metadata", "redacted", "full"}},
    "session_trace.max_payload_chars": {"type": int, "min": 1},
}


_SAVED_SET_REPR = re.compile(r"(?:frozenset|set)\((\{.*\})?\)", re.DOTALL)


def _parse_saved_set_repr(value: str) -> list[str] | None:
    """Return the strings of a saved ``frozenset(...)`` repr, or ``None``.

    Only a literal set of strings is accepted (``ast.literal_eval``, no code
    runs); anything else is ``None`` and takes the normal list parsing.
    """
    match = _SAVED_SET_REPR.fullmatch(value)
    if match is None:
        return None
    if match.group(1) is None:
        return []
    import ast

    try:
        parsed = ast.literal_eval(match.group(1))
    except Exception:
        # literal_eval fails in many ways on hostile text (ValueError,
        # TypeError, OverflowError, RecursionError, ...); any failure means
        # "not a saved repr" and the value takes the normal list parsing.
        return None
    if not isinstance(parsed, set) or not all(isinstance(item, str) for item in parsed):
        return None
    return sorted(parsed)


def _split_scalar_list_string(value: str) -> list[object]:
    """Split a CLI/API string into the items of a scalar list field.

    Two spellings are accepted: a JSON array (the shape ``config.json`` and the
    configuration guide show) and a comma list. A JSON array that parses is used
    verbatim, so ``'["*node_modules*"]'`` stops being stored as a one-element
    list holding the JSON text (issue #1993).

    A value that opens with ``[`` but fails to parse is rejected only when it
    also closes with ``]`` and carries a double quote — the shape nothing but a
    botched JSON array has. Everything else falls back to comma splitting, which
    keeps gitignore character-class globs (``[abc]*.log``, and the quoted
    ``["abc]*.log`` that ``pathspec`` also accepts) working as literal patterns.

    Accepting both spellings makes a handful of inputs ambiguous: ``'["a"]'`` is
    a one-element JSON array *and* a pathspec character class matching the
    single character ``a`` or ``"``. JSON wins, deliberately — that reading is
    what a user copying from
    ``config.json`` means, and a character class holding a double quote is
    vanishingly rare next to the silent-empty-pattern failure this fixes. Write
    such a pattern as a JSON array (``'["[\\"a\\"]"]'``) to get it verbatim.
    """
    stripped = value.strip()
    if stripped.startswith("["):
        import json as _json

        try:
            parsed = _json.loads(stripped)
        except _json.JSONDecodeError as exc:
            if stripped.endswith("]") and '"' in stripped:
                raise ValueError(
                    f"looks like a JSON array but is not valid JSON ({exc}). "
                    'Use a JSON array (\'["*a*", "*b*"]\') or a comma list '
                    "('*a*,*b*')"
                ) from exc
        else:
            if isinstance(parsed, list):
                for idx, item in enumerate(parsed):
                    if not isinstance(item, (str, int, float, bool)):
                        raise ValueError(
                            f"item[{idx}]: expected a string or number, got {type(item).__name__}"
                        )
                return list(parsed)
    return [s.strip() for s in value.split(",")]


def coerce_and_validate(
    value: object, constraint: dict | None, *, for_write: bool = True
) -> object:
    """Coerce *value* to the expected type and validate min/max/allowed constraints.

    ``for_write`` adds the constraint's ``write_validator``: a check applied
    when a surface writes a new value (``mm config set``, the web PATCH,
    ``mem_config``) but not when a config file is loaded, so a value saved
    before the check existed keeps loading. Only the ``config.json`` loader
    passes ``False``; the fragment loader reads ``validator`` directly and
    never sees ``write_validator``. The default is ``True`` so a new
    mutation surface gets the check without opting in.
    """
    if constraint is None:
        return value

    expected_type = constraint["type"]

    if expected_type is bool:
        if isinstance(value, bool):
            coerced: bool | int | float | str | list[object] = value
        elif isinstance(value, str):
            low = value.lower()
            if low in ("true", "1", "yes"):
                coerced = True
            elif low in ("false", "0", "no"):
                coerced = False
            else:
                raise ValueError(f"cannot convert '{value}' to bool")
        elif isinstance(value, (int, float)):
            coerced = bool(value)
        else:
            raise ValueError(f"cannot convert {type(value).__name__} to bool")
    elif expected_type is int:
        if not isinstance(value, (str, int, float)):
            raise ValueError(f"cannot convert {type(value).__name__} to int")
        try:
            coerced = int(value)
        except (TypeError, ValueError, OverflowError):
            raise ValueError(f"cannot convert '{value}' to int")
    elif expected_type is float:
        if not isinstance(value, (str, int, float)):
            raise ValueError(f"cannot convert {type(value).__name__} to float")
        try:
            coerced = float(value)
        except (TypeError, ValueError, OverflowError):
            raise ValueError(f"cannot convert '{value}' to float")
    elif expected_type is str:
        if isinstance(value, (dict, list)):
            raise ValueError(f"cannot convert {type(value).__name__} to str")
        coerced = str(value)
    elif expected_type is list:
        item_type = constraint.get("item_type", float)
        expected_len = constraint.get("length")
        # ``list[BaseModel]`` (e.g. ``namespace.rules``): accept a JSON
        # string or list of dicts/model instances and validate each entry
        # via ``model_validate``. Mirrors ``load_config_d``'s APPEND
        # coercion so mutation paths (PATCH /api/config, mm config set)
        # stay in sync with the load path.
        if isinstance(item_type, type) and issubclass(item_type, BaseModel):
            if isinstance(value, str):
                import json as _json

                try:
                    parsed = _json.loads(value)
                except _json.JSONDecodeError as exc:
                    raise ValueError(f"cannot parse JSON: {exc}") from exc
            else:
                parsed = value
            if not isinstance(parsed, list):
                raise ValueError(
                    f"cannot convert {type(parsed).__name__} to list[{item_type.__name__}]"
                )
            coerced_items: list[object] = []
            for idx, item in enumerate(parsed):
                if isinstance(item, item_type):
                    coerced_items.append(item)
                elif isinstance(item, dict):
                    try:
                        coerced_items.append(item_type.model_validate(item))
                    except ValidationError as exc:
                        raise ValueError(
                            f"item[{idx}]: {validation_error_message(exc, fields=True)}"
                        ) from exc
                else:
                    raise ValueError(
                        f"item[{idx}]: expected dict or {item_type.__name__}, "
                        f"got {type(item).__name__}"
                    )
            coerced = coerced_items
            if expected_len is not None and len(coerced) != expected_len:
                raise ValueError(f"expected length {expected_len}, got {len(coerced)}")
        else:
            recovered = (
                _parse_saved_set_repr(value.strip())
                if isinstance(value, str)
                and not for_write
                and constraint.get("reads_saved_set_repr")
                else None
            )
            parts: list[object]
            if recovered is not None:
                parts = list(recovered)
            elif isinstance(value, str):
                parts = _split_scalar_list_string(value)
            elif isinstance(value, (list, tuple)):
                parts = list(value)
            else:
                raise ValueError(f"cannot convert {type(value).__name__} to list")
            if item_type in (int, float) and any(isinstance(p, bool) for p in parts):
                # ``float(True)`` happily yields 1.0, which would let a
                # boolean ride into numeric list fields ahead of any
                # validator (#2094 review) — reject it as a type error.
                raise ValueError(f"cannot convert list items to {item_type.__name__}")
            if any(isinstance(p, (dict, list)) for p in parts):
                raise ValueError(f"cannot convert list items to {item_type.__name__}")
            try:
                coerced = [item_type(p) for p in parts]
            except (TypeError, ValueError, OverflowError):
                raise ValueError(f"cannot convert list items to {item_type.__name__}")
            if expected_len is not None and len(coerced) != expected_len:
                raise ValueError(f"expected length {expected_len}, got {len(coerced)}")
    else:
        coerced = cast("bool | int | float | str | list[object]", value)

    min_val = constraint.get("min")
    if (
        isinstance(min_val, (int, float))
        and isinstance(coerced, (int, float))
        and coerced < min_val
    ):
        raise ValueError(f"must be >= {min_val}, got {coerced}")
    max_val = constraint.get("max")
    if (
        isinstance(max_val, (int, float))
        and isinstance(coerced, (int, float))
        and coerced > max_val
    ):
        raise ValueError(f"must be <= {max_val}, got {coerced}")
    if "allowed" in constraint and coerced not in constraint["allowed"]:
        raise ValueError(f"must be one of {constraint['allowed']}, got {coerced!r}")

    validator = constraint.get("validator")
    if callable(validator):
        validator(coerced)
    write_validator = constraint.get("write_validator")
    if for_write and callable(write_validator):
        write_validator(coerced)

    return coerced


# ---------------------------------------------------------------------------
# Config persistence: ~/.memtomem/config.json override layer
# ---------------------------------------------------------------------------

_CONFIG_OVERRIDE_PATH = Path("~/.memtomem/config.json")


def _override_path() -> Path:
    return _CONFIG_OVERRIDE_PATH.expanduser()


#: Sentinel for "config.json holds no entry for this key" — distinct from a
#: pinned ``null``, which is a value the file really carries.
MISSING = object()


@dataclass(frozen=True)
class SaveReceipt:
    """What ``config.json`` held before and after one delta-only write.

    Both snapshots are taken inside the write lock, so a key's before/after
    pair describes *this* save and not a concurrent writer's (issue #2108).
    """

    before: dict
    after: dict

    def pinned_before(self, section_name: str, field_name: str) -> object:
        return _section_value(self.before, section_name, field_name)

    def pinned_after(self, section_name: str, field_name: str) -> object:
        return _section_value(self.after, section_name, field_name)

    def pruned(self, section_name: str, field_name: str) -> bool:
        """True when the write removed an entry the file previously pinned."""
        return (
            self.pinned_after(section_name, field_name) is MISSING
            and self.pinned_before(section_name, field_name) is not MISSING
        )


def _section_value(data: dict, section_name: str, field_name: str) -> object:
    section = data.get(section_name)
    if not isinstance(section, dict) or field_name not in section:
        return MISSING
    return section[field_name]


@dataclass(frozen=True)
class EnvBinding:
    """Which environment variable supplies a config field, and in what shape.

    ``whole_section`` distinguishes the two spellings pydantic-settings binds
    a nested model from, because the remedy differs: unsetting a
    ``MEMTOMEM_<SECTION>__<FIELD>`` variable releases one field, while
    unsetting a ``MEMTOMEM_<SECTION>`` variable releases every field its JSON
    payload carries. A reporting surface that named the section variable
    without saying so would be advising a wider change than the reader asked
    for.
    """

    name: str
    whole_section: bool


def _decode_section_payload(name: str, environ: Mapping[str, str] | None = None) -> dict | None:
    """The JSON object a whole-section env var carries, or ``None``.

    ``None`` covers every reading under which the variable supplies no field:
    unset, unparseable, or parsed to something other than an object. Those
    first two make ``Mem2MemConfig()`` raise, so a live server never reaches
    the loaders with one — but this helper is also called from reporting
    surfaces long after construction, on an environment that may have moved
    since, so it answers rather than raises.

    The payload is never logged or returned to a caller: a section variable
    can carry ``api_key`` alongside the field being asked about.
    """
    import json as _json

    raw = (os.environ if environ is None else environ).get(name)
    if raw is None:
        return None
    try:
        parsed = _json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _payload_outranks_delimiter(payload: dict, field_name: str) -> bool:
    """With both shapes bound, does the section payload supply ``field_name``?

    Which of the two reaches the model is decided by pydantic-settings' merge,
    and that merge is measured, not assumed (pydantic-settings 2.15): the
    exploded ``__`` variable is deep-updated into the decoded payload under
    the *exact lower-case* key — replacing it in place when the payload
    already spells it that way, appended at the end when it does not — and the
    payload's case spellings are then folded in insertion order, last one
    standing. So ``{"onnx_batch_size": 7, "ONNX_BATCH_SIZE": 9}`` beats a
    delimiter variable (the upper spelling folds in after it) while
    ``{"ONNX_BATCH_SIZE": 9, "onnx_batch_size": 7}`` loses to it.

    Payloads that spell one field twice are pathological, but the answer here
    is a variable name we hand an operator to unset, so it names the one that
    is actually supplying the value. Callers establish that the payload
    carries the field at all before asking.
    """
    if field_name not in payload:
        # The delimiter's value is appended after every spelling here.
        return False
    spellings = [key for key in payload if isinstance(key, str) and key.lower() == field_name]
    return spellings[-1] != field_name


def env_binding_owning(
    section_name: str, field_name: str, *, environ: Mapping[str, str] | None = None
) -> EnvBinding | None:
    """The env binding that actually *wins* this key, or ``None``.

    This is the single source of truth for "does the environment own this
    key": both override loaders (``load_config_overrides`` /
    ``load_config_d``) call it to decide whether to yield, and the reporting
    surfaces (``mm config set``, ``mem_config(persist=True)``,
    ``mm sync-doctor``) call it to decide what to tell the user (issue
    #2108). One function, so "read by pydantic" and "honoured by the loaders"
    cannot drift apart.

    pydantic-settings binds a nested model from the environment two ways and
    ``Mem2MemConfig`` accepts both, so both are recognised here (issue
    #2390)::

        MEMTOMEM_EMBEDDING__ONNX_BATCH_SIZE=7        # one field
        MEMTOMEM_EMBEDDING='{"onnx_batch_size": 7}'  # the whole section

    Recognising only the first is what #2390 reported: pydantic read the JSON
    spelling, the loaders did not honour it, and ``config.json`` was written
    back over a value the environment had supplied — the opposite of what the
    same setting does under the other spelling.

    Matching is case-insensitive, because that is how pydantic-settings reads
    the variable in the first place (``case_sensitive`` defaults to false).
    An exact-case test here used to make a lowercase export win at
    construction and then quietly lose to ``config.json`` (issue #2109).

    Folding with ``str.lower`` is not a style choice: it is the operation
    pydantic-settings performs, and the two directions are not equivalent for
    every character. ``"MEMTOMEM_\u017fEARCH__DEFAULT_TOP_K".upper()`` is the
    canonical name (U+017F LATIN SMALL LETTER LONG S uppercases to "S") while
    its lowercase form is not — so an upper-fold here would make the loaders
    yield to a variable pydantic never read, dropping ``config.json`` in
    favour of nothing at all.

    Returned as the environment spells it — that is the name the caller has
    to ``unset`` — which is the canonical uppercase form on Windows, where
    ``os.environ`` normalises keys. If several spellings of the same name are
    exported at once, the last one in ``os.environ`` order is returned,
    because that is the one pydantic-settings reads: it folds the environment
    into a case-normalised dict, so the later entry overwrites the earlier
    (measured against pydantic-settings 2.15). Naming any other spelling would
    point the user at a variable that is not supplying the value — though
    unsetting it then reveals the next spelling rather than ``config.json``,
    which is why the reporting surfaces phrase the remedy over every spelling
    of the name rather than over the one they print.

    That last-wins rule is why the winning *section* name is chosen before its
    payload is read rather than after: a later ``memtomem_embedding='{}'``
    shadows an earlier ``MEMTOMEM_EMBEDDING='{"onnx_batch_size": 7}'``
    entirely, so picking the last name that happens to carry the field would
    name a variable pydantic never read and hold ``config.json`` back for
    nothing.

    *environ* stands in for ``os.environ``, for a load that is given its
    environment (:meth:`Mem2MemConfig.from_environment`).
    """
    bindings = env_bindings_for(section_name, field_name, environ=environ)
    return bindings[0] if bindings else None


def env_bindings_for(
    section_name: str, field_name: str, *, environ: Mapping[str, str] | None = None
) -> tuple[EnvBinding, ...]:
    """Every *shape* the environment binds this field through, the winner first.

    At most two entries, one per shape. A second entry means removing the
    winner hands the field to the other shape rather than to ``config.json``,
    which is the difference between advice that works and advice that looks
    like it worked — so a surface that tells the user what to unset asks for
    the whole tuple, while a loader deciding whether to yield reads only the
    first (:func:`env_binding_owning`).

    Same-*name* collisions are not separate entries: several case spellings of
    one name are one shape, and the reporting surfaces already phrase their
    remedy over every spelling of the name rather than over the one they
    print.
    """
    field_wanted = f"memtomem_{section_name}__{field_name}".lower()
    section_wanted = f"memtomem_{section_name}".lower()
    field_var: str | None = None
    section_var: str | None = None
    for name in os.environ if environ is None else environ:
        lowered = name.lower()
        if lowered == field_wanted:
            field_var = name
        elif lowered == section_wanted:
            section_var = name

    payload = _decode_section_payload(section_var, environ) if section_var is not None else None
    section_carries = payload is not None and any(
        isinstance(key, str) and key.lower() == field_name.lower() for key in payload
    )
    if field_var is None:
        if section_carries:
            return (EnvBinding(cast(str, section_var), whole_section=True),)
        return ()

    delimiter = EnvBinding(field_var, whole_section=False)
    if not section_carries:
        return (delimiter,)

    section = EnvBinding(cast(str, section_var), whole_section=True)
    if _payload_outranks_delimiter(cast(dict, payload), field_name.lower()):
        return (section, delimiter)
    return (delimiter, section)


def environment_without_indexing_fields(
    environ: Mapping[str, str], fields: Collection[str]
) -> tuple[dict[str, str], list[str]]:
    """*environ* with no variable setting one of these ``indexing`` *fields*, and the names of
    those that did.

    For a load that asks what applies once the variables are unset
    (:meth:`Mem2MemConfig.from_environment`). A ``MEMTOMEM_INDEXING`` value loses
    only these fields: its other ones can decide whether a file's ``indexing``
    section is usable at all. Of several case spellings of that name the last is
    the one read, so only it can be named.
    """
    import json as _json

    section = "memtomem_indexing"
    field_names = {f"{section}__{field}" for field in fields}
    bare: dict[str, str] = {}
    names: list[str] = []
    section_name: str | None = None
    for name, value in environ.items():
        lowered = name.lower()
        if lowered in field_names:
            names.append(name)
            continue
        if lowered == section:
            section_name = None
            payload = _decode_section_payload(name, environ)
            if payload is not None:
                kept = {key: item for key, item in payload.items() if key.lower() not in fields}
                if len(kept) != len(payload):
                    section_name = name
                    value = _json.dumps(kept)
        bare[name] = value
    return bare, names + ([section_name] if section_name else [])


def env_var_owning(
    section_name: str, field_name: str, *, environ: Mapping[str, str] | None = None
) -> str | None:
    """The name of the env var that wins this key, or ``None``.

    Thin reading of :func:`env_binding_owning` for the callers that only need
    the name — the loaders, whose gate is "does the environment own this at
    all". Surfaces that *advise* the user go through ``env_binding_owning``
    instead, because the advice depends on which shape supplies the value.
    """
    binding = env_binding_owning(section_name, field_name, environ=environ)
    return binding.name if binding is not None else None


def persistence_suffix(key: str, receipt: SaveReceipt | None) -> str:
    """Say what ``persist=True`` actually left in config.json (issue #2108).

    ``save_config_overrides`` writes a delta, so a value matching the lower
    layers (an env var, a ``config.d`` fragment, or the default) is pruned
    rather than stored — "(persisted to config.json)" would be a claim the
    file does not back. The runtime mutation happened either way; only the
    durability half of the message changes. The receipt is read instead of
    the file so a concurrent writer cannot rewrite the answer underneath us.
    ``mem_config`` and the web ``PATCH /api/config`` report both use it.
    """
    if receipt is None:
        return " (runtime only — not persisted)"

    section_name, _, field_name = key.partition(".")
    binding = env_binding_owning(section_name, field_name)
    # Both env shapes outrank the file, so both break the ``persist`` promise;
    # they differ only in what the operator has to change, which is why the
    # whole-section shape says where the value is coming from (issue #2390).
    takes_precedence = (
        f"{binding.name} carries this field in its JSON payload and takes precedence"
        if binding is not None and binding.whole_section
        else f"{binding.name} takes precedence"
        if binding is not None
        else ""
    )
    if receipt.pinned_after(section_name, field_name) is not MISSING:
        if binding is None:
            return " (persisted to config.json)"
        # "survives server restarts" is the documented promise of persist=True,
        # and an env var breaks exactly that half: the next start reads the
        # variable, not the file.
        return (
            f" (persisted to config.json, but {takes_precedence} — "
            f"a restart reads that variable, not this value)"
        )
    reason = (
        takes_precedence
        if binding is not None
        else "the value already comes from a lower layer (default, embedding profile, or config.d)"
    )
    return f" (runtime only — not written to config.json: {reason})"


def validation_error_message(exc: ValidationError, *, fields: bool = False) -> str:
    """Flatten a ``ValidationError`` into one human-readable line.

    Pydantic prefixes messages raised from a validator with ``"Value error, "``;
    that prefix is noise in a CLI line, an MCP tool reply, or a ``rejected``
    entry, so it is stripped. Several errors are joined with ``"; "``.

    ``fields`` puts the field's name before each message, for a caller whose own
    text names only the section or the list entry.
    """
    msgs = []
    for error in exc.errors():
        msg = error.get("msg", "")
        if msg.startswith("Value error, "):
            msg = msg[len("Value error, ") :]
        where = ".".join(str(part) for part in error.get("loc", ()))
        msgs.append(f"{where}: {msg}" if fields and where else msg)
    return "; ".join(msgs) if msgs else str(exc)


@dataclass(frozen=True)
class ConfigLoadDiagnostic:
    """One config section, or one whole file, a loader could not use and ignored.

    Both loaders treat a section as a transaction: if the assembled section
    fails its cross-field validation, nothing from *that file* is kept for it
    and the pre-layer baseline stands. Tolerant loads only logged that, so a
    stale ``embedding.dimension`` left over from a previous model could put
    the running server on ``provider="none"`` with no surface reporting it
    (#2385 item 3).

    This records the **event**, not the effective state: an early ``config.d``
    fragment can be rejected and a later fragment — or ``config.json`` — can
    still supply a valid section. So the wording is "that file's values for
    the section were ignored", never "the section is running on defaults".
    Read the config itself for what is in effect.

    ``section`` is ``None`` when the whole file was unusable: unreadable, not
    valid JSON, or not a JSON object. Which sections it set is then unknown.
    """

    section: str | None
    path: str
    error: str
    layer: Literal["config.json", "config.d"]

    def as_status_warning(self) -> dict[str, str]:
        """Render as a ``collect_status_report`` warning entry.

        String values only: the status renderer special-cases ``dict`` values
        as the embedding ``provider/model (Nd)`` block, so a nested payload
        would render as a ``KeyError``-shaped surprise there.
        """
        if self.section is None:
            return {
                "kind": "config_file_unusable",
                "path": self.path,
                "error": self.error,
                "fix": f"fix or remove {self.path}: {self.error} (the whole file is ignored)",
            }
        return {
            "kind": "config_section_rejected",
            "section": self.section,
            "path": self.path,
            "error": self.error,
            "fix": (
                f"fix [{self.section}] in {self.path}: {self.error} "
                f"(that file's values for the section are ignored until it validates)"
            ),
        }


def _rejected_sections(config: object, section: str) -> list[str]:
    """One line per file whose *section* settings could not be used.

    ``[section] in <file>: <reason>`` for a rejected section, and
    ``<file>: <reason>`` for a file that was unusable as a whole: it may have
    held settings for *section*, and nothing here can tell (#4336).

    The file is named without its directory, because the Web UI must not
    show one; the loader's own warning and ``mm config show`` print the full path.
    """
    lines = []
    for entry in getattr(config, "load_diagnostics", ()):
        if entry.section in (None, section):
            prefix = "" if entry.section is None else f"[{section}] in "
            lines.append(scrub_text(f"{prefix}{_config_file_label(entry)}: {entry.error}"))
    return lines


def _config_file_label(entry: ConfigLoadDiagnostic) -> str:
    """The file's name without its directory."""
    name = Path(entry.path).name
    return f"config.d/{name}" if entry.layer == "config.d" else name


def rejected_embedding_sections(config: object) -> list[str]:
    """One line per file whose embedding settings could not be used."""
    return _rejected_sections(config, "embedding")


def rejected_embedding_files(config: object) -> list[str]:
    """The files :func:`rejected_embedding_sections` lists, by name only.

    For advice that travels further than the diagnostics do: a reason can quote
    the rejected value, and ``mm config show`` gives it (#4458).
    """
    return list(
        dict.fromkeys(
            scrub_text(_config_file_label(entry))
            for entry in getattr(config, "load_diagnostics", ())
            if entry.section in (None, "embedding")
        )
    )


def incomplete_embedding_identity_reason(config: object) -> str | None:
    """Return why *config*'s embedding identity is incomplete, or ``None``."""
    embedding = getattr(config, "embedding", None)
    if embedding is None:
        return None
    from memtomem.embedding.identity import embedding_identity_complete

    provider = getattr(embedding, "provider", None)
    model = getattr(embedding, "model", None)
    if embedding_identity_complete(provider, model):
        return None
    if not (provider or "").strip():
        return "Missing embedding.provider."
    return scrub_text(f"Missing embedding.model for provider {provider!r}.")


def _unseen_entry_reason(entry: Path) -> str | None:
    """Why the loaders saw no file at *entry* although something is there.

    They take a link whose target is missing for a missing file, and on Python
    3.14 a file they may not reach, or that an I/O error hides, as well.
    ``lstat`` answers the same on every version. Only real absence gives no
    reason.
    """
    try:
        # A Windows junction is a directory to ``lstat``, and redirects like a link.
        if not (stat.S_ISLNK(os.lstat(entry).st_mode) or entry.is_junction()):
            return None
        return None if stat_if_present(entry) is not None else "a link to a file that is missing"
    except (FileNotFoundError, NotADirectoryError):
        return None
    except PermissionError:
        return "may not be read"
    except OSError as exc:
        return f"could not be checked: {exc.strerror or type(exc).__name__}"


def dropped_store_variable(config: object) -> str | None:
    """The variable said to own ``storage.sqlite_path`` that did not set it, or ``None``.

    ``MEMTOMEM_STORAGE=null`` makes the settings drop
    ``MEMTOMEM_STORAGE__SQLITE_PATH``: the default path is in effect, and the
    loaders still leave the path to the variable. Ask before a file layer is
    applied: a section the loaders rebuild no longer shows which of its values
    the environment set.
    """
    owner = env_var_owning("storage", "sqlite_path")
    storage = getattr(config, "storage", None)
    if owner and storage is not None and "sqlite_path" not in storage.model_fields_set:
        return owner
    return None


def unknown_store_reasons(config: object) -> list[str]:
    """Why ``storage.sqlite_path`` may not be the path the user configured.

    One entry for each config file, or ``storage`` section in one, that could not
    be used. The value in effect then comes from what was left, often the default
    path, so a command that deletes a store must not take it for the user's. Empty
    when an environment variable sets the path, since that one wins over the files.
    """
    if env_var_owning("storage", "sqlite_path"):
        return []
    fragments = _config_d_path()
    entries = [("", _override_path()), ("", fragments)]
    if fragments.is_dir():
        # The names the fragment loader would read, labelled as its diagnostics are.
        entries += [("config.d/", p) for p in sorted(fragments.iterdir()) if p.suffix == ".json"]
    unseen = [
        scrub_text(f"{layer}{entry.name}: {reason}")
        for layer, entry in entries
        if (reason := _unseen_entry_reason(entry)) is not None
    ]
    return [*_rejected_sections(config, "storage"), *unseen]


def embedding_reset_refusal(config: object, *, after_fix: str) -> str | None:
    """Why an embedding reset to *config* must not run, or ``None`` when it may.

    A reset deletes every vector and records the config's embedding identity.
    When a file or its embedding section could not be used, that identity is
    whatever was left without it (often provider ``none``), not what the user
    wrote (#4325, #4336). A missing file is not a failure and does not refuse.
    Any such layer refuses, even when a later one supplied a valid section:
    there is nothing here to compare the effective values with.

    An incomplete effective identity (for example ``openai`` or ``ollama``
    with an empty ``embedding.model``) is also refused before any vectors are
    deleted or metadata is overwritten (#4335).
    """
    rejected = rejected_embedding_sections(config)
    if rejected:
        return (
            "Embedding reset refused; no vectors were deleted. Part of the config could not be "
            f"used, so the embedding settings in effect may not be yours: {'; '.join(rejected)}. "
            "Fix each file named here. If that restores the stored settings, restart any "
            f"running server and do not reset. Otherwise {after_fix}."
        )
    incomplete = incomplete_embedding_identity_reason(config)
    if incomplete is not None:
        return (
            f"Embedding reset refused; no vectors were deleted. {incomplete} "
            "Set it first. If that restores the stored settings, restart any running server and "
            f"do not reset. Otherwise {after_fix}."
        )
    return None


def _record_load_diagnostic(
    config: object,
    *,
    section: str | None,
    path: object,
    error: str,
    layer: Literal["config.json", "config.d"],
) -> None:
    """Append a rejection to the config's load diagnostics, if it has any.

    Tolerant by design: the loaders accept any object with the section
    attributes (tests build partial doubles), so a missing private attribute
    must not turn a config warning into a crash.
    """
    diagnostics = getattr(config, "_load_diagnostics", None)
    if diagnostics is None:
        return
    diagnostics.append(
        ConfigLoadDiagnostic(section=section, path=str(path), error=error, layer=layer)
    )


def _reset_load_diagnostics(config: object, layer: Literal["config.json", "config.d"]) -> None:
    """Drop this layer's previous entries before it re-reads.

    Each loader owns its own layer, so re-loading the same config object
    replaces that layer's record instead of appending a second copy, while
    the other layer's entries survive. ``load_config_d`` always runs before
    ``load_config_overrides`` on any given object (verified across all call
    sites), so neither ordering loses a live entry.
    """
    if layer == "config.json" and isinstance(config, Mem2MemConfig):
        config._override_sets_memory_dirs = False
        config._deferred_memory_dirs = None
    diagnostics = getattr(config, "_load_diagnostics", None)
    if diagnostics is None:
        return
    diagnostics[:] = [d for d in diagnostics if d.layer != layer]


def section_invariant_error(section_obj: object, touched: Iterable[str]) -> str | None:
    """Cross-field validation error for a mutated section, if any.

    ``ConfigModel`` sub-configs don't set ``validate_assignment``, so the
    section's ``@model_validator(mode="after")`` never runs for a bare
    ``setattr``. This mirrors the re-validation ``load_config_overrides``
    performs, including its two subtleties:

    * ``exclude_defaults`` keeps untouched defaulted legacy fields (e.g.
      ``rerank.top_k``) out of the payload so they don't re-fire their
      ``mode="before"`` deprecation; the *touched* keys are overlaid back so
      they are checked even when their value equals the default.
    * ``catch_warnings(record=True)`` forces ``simplefilter("always")`` so an
      ambient ``-W error`` / ``PYTHONWARNINGS=error`` cannot turn an internal
      validation pass into a traceback.

    A check only — no coerced model is assigned back.
    """
    import warnings

    # warnings=False: see the loaders below.
    dumped = section_obj.model_dump(warnings=False)  # type: ignore[attr-defined]
    payload = section_obj.model_dump(exclude_defaults=True, warnings=False)  # type: ignore[attr-defined]
    payload.update({key: dumped[key] for key in touched if key in dumped})
    try:
        with warnings.catch_warnings(record=True):
            warnings.simplefilter("always")
            type(section_obj).model_validate(payload)  # type: ignore[attr-defined]
    except ValidationError as exc:
        return validation_error_message(exc)
    return None


_NOT_AN_OBJECT = "not a JSON object"


@dataclass(frozen=True)
class _ConfigFileSnapshot:
    """One read shared by profile resolution and the real load, scoped to a build.

    Capture errors rather than logging them here: each loader retains its own
    strict/tolerant policy and reports failures at the normal replay position.
    """

    path: Path
    data: Any = None
    error: OSError | ValueError | None = None
    exists: bool = True
    # Content a save is about to write. A warning would say that the file holds it.
    proposed: bool = False

    def unusable_reason(self) -> str | None:
        """Why no section can be read from this file, or ``None`` when one can.

        Names no path: an ``OSError``'s own text carries the full one, and the
        Web UI must not show a directory.
        """
        if isinstance(self.error, OSError):
            return f"could not be read: {self.error.strerror or type(self.error).__name__}"
        if self.error is not None:
            return f"not valid JSON: {self.error}"
        if not isinstance(self.data, dict):
            return _NOT_AN_OBJECT
        return None

    def require_access(self) -> None:
        if isinstance(self.error, PermissionError):
            raise ConfigPathAccessError(inaccessible_path_message(self.path)) from self.error

    def embedding_only(self) -> "_ConfigFileSnapshot":
        data = self.data
        return _ConfigFileSnapshot(
            self.path,
            {"embedding": data["embedding"]}
            if isinstance(data, dict) and "embedding" in data
            else {},
        )


def _read_config_file(
    path: Path, *, optional: bool = False, require_access: bool = False
) -> _ConfigFileSnapshot:
    import json

    if optional:
        if require_access:
            try:
                present = stat_if_present(path) is not None
            except PermissionError as exc:
                return _ConfigFileSnapshot(path, error=exc)
        else:
            present = path.exists()
        if not present:
            return _ConfigFileSnapshot(path, exists=False)
    try:
        return _ConfigFileSnapshot(path, data=json.loads(path.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError) as exc:
        return _ConfigFileSnapshot(path, error=exc)


class UnusableConfigFileError(ValueError):
    """config.json exists but a save cannot keep what it holds (#4339)."""


class UnsavedDependencyError(UnusableConfigFileError):
    """A load would not accept an edited section of the merged file (#4431)."""


def _read_config_under_lock(path: Path) -> _ConfigFileSnapshot:
    """config.json as a writer finds it, with every way of failing to read it captured."""
    try:
        return _read_config_file(path, optional=True, require_access=True)
    except (OSError, UnicodeDecodeError) as exc:
        return _ConfigFileSnapshot(path, error=exc)


def _read_config_for_save(
    path: Path, config: object, *, snapshot: _ConfigFileSnapshot | None = None
) -> dict[str, Any]:
    """config.json as the base for saving *config*; ``{}`` when it is missing.

    *snapshot* is the file as the caller already read it under the lock.

    Refuses a file whose content the write would lose: one that cannot be read
    as a JSON object, or that holds a known section which is not an object.
    An unknown top-level key is kept as it is, so it does not refuse.

    Also refuses when *config* was loaded while the file was in that state.
    The file can be usable by now, and saving would replace its values with
    the ones *config* fell back to. A section that failed validation is not
    that state: the save keeps it as it is (#4363).

    The message names no directory, because the Web UI shows it.
    """
    if snapshot is None:
        snapshot = _read_config_under_lock(path)
    reason = snapshot.unusable_reason() if snapshot.exists else None
    if reason is None and snapshot.exists:
        broken = [
            f"[{name}]"
            for name, value in snapshot.data.items()
            if name in Mem2MemConfig.model_fields and not isinstance(value, dict)
        ]
        if broken:
            reason = f"{', '.join(broken)} {_NOT_AN_OBJECT}"
    if reason is not None:
        raise UnusableConfigFileError(
            f"{path.name} was left unchanged because it cannot be used: {reason}. "
            "Fix the file or move it away first"
        )
    if any(
        entry.layer == "config.json" and (entry.section is None or entry.error == _NOT_AN_OBJECT)
        for entry in getattr(config, "load_diagnostics", ())
    ):
        raise UnusableConfigFileError(
            f"{path.name} was left unchanged because the settings in use were loaded while it "
            "could not be used. Run the command again, or restart the server"
        )
    return snapshot.data if snapshot.exists else {}


def _read_config_fragments(
    directory: Path, *, require_access: bool = False
) -> Iterator[_ConfigFileSnapshot]:
    if not require_access:
        # Optional loads keep pathlib's native probe and directory-listing behavior.
        if directory.is_dir():
            for path in sorted(
                p for p in directory.iterdir() if p.is_file() and p.suffix == ".json"
            ):
                yield _read_config_file(path)
        return

    try:
        info = stat_if_present(directory)
        if info is None or not stat.S_ISDIR(info.st_mode):
            return
        for path in sorted(directory.iterdir()):
            if path.suffix == ".json":
                info = stat_if_present(path)
                if info is not None and stat.S_ISREG(info.st_mode):
                    yield _read_config_file(path)
    except PermissionError as exc:
        raise ConfigPathAccessError(inaccessible_path_message(exc.filename)) from exc


def _ignore_config_message(*args: object, **kwargs: object) -> None:
    """A per-call reporting sink; never changes process-wide logging state."""


def _embedding_first(sections: Mapping[str, object]) -> list[tuple[str, object]]:
    """Order one file's sections so ``embedding`` applies before the rest.

    Section validation reads the selected embedding profile, and a file may
    list ``indexing`` before the ``embedding`` that selects it. Otherwise the
    file's key order is kept.
    """
    return sorted(sections.items(), key=lambda item: item[0] != "embedding")


_PROTECTION_FIELD = "read_only_memory_dirs"


def _rejects_a_protection_request(
    section_name: str, payload: Mapping[str, Any], layer_keys: Iterable[str]
) -> bool:
    """True when dropping this rejected section would silently remove protection.

    The section loaders are deliberately tolerant: an invalid section is warned
    about and its file's values ignored, so one bad key in one fragment cannot
    stop the server. For ``indexing.read_only_memory_dirs`` that tolerance
    inverts the user's intent. Ignoring the section restores the previous value
    — often an empty list — so a configuration that *asked* for roots to be
    protected yields a running process with no protection at all and the
    writable roots intact. The failure is silent in the one direction that
    matters, and the log line arrives after the writers already hold the old
    policy. So this one request is fail-closed: refusing to start is
    recoverable, writing to a vault the user believed was protected is not.

    ``layer_keys`` is what keeps that from overreaching, and it is the whole
    reason this takes three arguments. ``payload`` is the *accumulated* section,
    so it still carries protection an earlier layer legitimately installed;
    deciding on it alone turned an unrelated typo in a later fragment into a
    refused startup — the fragment never mentioned the field, and rolling it
    back would have preserved the protection already in place. Only a layer that
    itself set the field can lose a request by being dropped.
    """
    if section_name != "indexing" or _PROTECTION_FIELD not in set(layer_keys):
        return False
    # Not ``bool(...)``: ``null``, ``false``, ``""`` and ``{}`` are all falsey
    # and all *malformed* here, and treating them as "asked for nothing" let
    # them through with protection silently empty — the very outcome this
    # exists to prevent. An empty list is the one falsey value that genuinely
    # means "no read-only roots", so it alone stays tolerable.
    value = payload.get(_PROTECTION_FIELD)
    return value != []


def _validate_loaded_section(
    config: "Mem2MemConfig",
    section_name: str,
    section_cls: Any,
    payload: dict[str, Any],
    assembled: dict[str, Any],
    *,
    indexing_profile_context: EmbeddingConfig | None = None,
) -> Any:
    """Validate explicit indexing pins against current, generic, then final defaults.

    The canonical builder supplies the final identity from the files it
    includes (#2439). Direct loaders keep their current-profile/generic
    behavior. The final arm only recovers a section both existing arms reject;
    complete runtime validation still owns the final combination.

    Generated values are validation inputs only. Restore the assembled unset
    values before committing, so normalization and delta saves retain their
    ownership of defaults.
    """
    if section_name != "indexing":
        return section_cls.model_validate(payload)

    from memtomem.embedding.profiles import e5_indexing_defaults

    def validate_with_defaults(profile: Mem2MemConfig) -> Any:
        generated = {
            key: value for key, value in e5_indexing_defaults(profile).items() if key not in payload
        }
        validated = section_cls.model_validate({**generated, **payload})
        for key in generated:
            object.__setattr__(validated, key, assembled[key])
        validated.model_fields_set.difference_update(generated)
        return validated

    try:
        return validate_with_defaults(config)
    except ValidationError:
        pass
    try:
        return section_cls.model_validate(payload)
    except ValidationError as generic_error:
        if indexing_profile_context is not None:
            profile = config.model_copy(update={"embedding": indexing_profile_context})
            try:
                return validate_with_defaults(profile)
            except ValidationError:
                pass
        raise generic_error


class RelativeConfigPathError(ValueError):
    """A configured path is relative in a process that refuses relative paths."""


# Set only by a shared daemon (``memtomem.server.daemon``). A daemon runs in a
# neutral working directory and serves clients in many others, so a relative
# configured path has no meaning there; every other process keeps today's
# meaning, relative to its own working directory.
_refuse_relative_paths = False

# The configured filesystem paths, per section class. A relative value in a
# neutral working directory would open, watch or write the wrong place, or, for
# the masking manifest, stop applying it silently.
_RELATIVE_PATH_FIELDS: dict[type, tuple[str, ...]] = {
    StorageConfig: ("sqlite_path",),
    IndexingConfig: (
        "memory_dirs",
        "project_memory_dirs",
        "read_only_memory_dirs",
        "retain_missing_dirs",
        "index_masking_manifest_path",
        "chunk_tokenizer_path",
    ),
    EmbeddingConfig: ("onnx_artifact_path",),
    ContextGatewayConfig: ("known_projects_path",),
    SessionTraceConfig: ("jsonl_path",),
}

_SECTION_NAMES: dict[type, str] = {
    StorageConfig: "storage",
    IndexingConfig: "indexing",
    EmbeddingConfig: "embedding",
    ContextGatewayConfig: "context_gateway",
    SessionTraceConfig: "session_trace",
}


def refuse_relative_config_paths() -> None:
    """Make every later config build and section assignment refuse relative paths."""
    global _refuse_relative_paths
    _refuse_relative_paths = True


def _is_relative_path_value(field: str, value: object) -> bool:
    text = str(value)
    if text == "":
        return False
    if field == "sqlite_path" and (text == ":memory:" or text.startswith("file:")):
        # Not paths; a daemon refuses them separately, as stores it cannot name.
        return False
    if field == "chunk_tokenizer_path":
        from memtomem.embedding.profiles import is_tokenizer_identifier

        if is_tokenizer_identifier(text):
            return False
    return not Path(text).expanduser().is_absolute()


def relative_section_paths(section_obj: object) -> list[str]:
    """The dotted names of ``section_obj``'s configured paths that are relative."""
    section_cls = type(section_obj)
    fields = _RELATIVE_PATH_FIELDS.get(section_cls, ())
    found: list[str] = []
    for field in fields:
        value = getattr(section_obj, field)
        values = value if isinstance(value, list) else [value]
        if any(_is_relative_path_value(field, item) for item in values):
            found.append(f"{_SECTION_NAMES[section_cls]}.{field}")
    return found


def relative_config_paths(config: Mem2MemConfig) -> list[str]:
    """The dotted names of every configured path in ``config`` that is relative."""
    found: list[str] = []
    for section_name in _SECTION_NAMES.values():
        found.extend(relative_section_paths(getattr(config, section_name)))
    return found


def _relative_paths_error(names: list[str]) -> RelativeConfigPathError:
    return RelativeConfigPathError(
        "a shared daemon cannot use a relative configured path, because it has no "
        "working directory of its own: " + ", ".join(names) + ". Use an absolute path or ~."
    )


def check_relative_config_paths(config: Mem2MemConfig) -> None:
    """Raise :class:`RelativeConfigPathError` if refusing and ``config`` has one."""
    if not _refuse_relative_paths:
        return
    try:
        found = relative_config_paths(config)
    except (RuntimeError, ValueError, OSError) as exc:
        raise RelativeConfigPathError(f"a configured path cannot be checked: {exc}") from exc
    if found:
        raise _relative_paths_error(found)


def assign_section_fields(section_obj: object, updates: Mapping[str, object]) -> dict[str, object]:
    """Assign already-coerced values to one config section, invariants enforced.

    The single "mutate a section" primitive shared by every mutation surface —
    ``mm config set``, the MCP ``mem_config`` tool, and ``PATCH /api/config``.
    Without it each surface takes the bare ``setattr`` path, so a combination
    the section validator rejects is written to ``config.json`` and then
    silently dropped by every subsequent load (#2110).

    The whole *update* is validated once, not each key in turn: the web
    settings card sends every dirty field of a section in one request, and a
    per-key check would reject a legal edit depending on dict order (raising
    ``min_chunk_tokens`` past the old ``max_chunk_tokens`` while also raising
    ``max_chunk_tokens`` is valid as a pair, invalid one key at a time).

    Coercion stays with the caller: the surfaces receive values in different
    shapes (CLI strings, JSON scalars) and already have their own coercion
    step.

    Returns ``{field: previous value}``. Raises ``ValueError`` with the
    validator's message if the resulting section is invalid, after restoring
    every previous value — cross-field invariants are about field
    *combinations*, so partial retention isn't meaningful.
    """
    old_values = {key: getattr(section_obj, key) for key in updates}
    fields_set = section_obj.model_fields_set if isinstance(section_obj, BaseModel) else None
    old_fields_set = fields_set.copy() if fields_set is not None else None
    for key, value in updates.items():
        if isinstance(old_values[key], frozenset) and isinstance(value, (list, tuple, set)):
            setattr(section_obj, key, frozenset(value))
        else:
            setattr(section_obj, key, value)
    invalid = section_invariant_error(section_obj, updates.keys())
    if invalid is None and _refuse_relative_paths:
        try:
            relative = relative_section_paths(section_obj)
        except (RuntimeError, ValueError, OSError) as exc:
            # ``expanduser`` of an unknown ``~user`` raises; refuse, and roll back below.
            invalid = f"a configured path cannot be checked: {exc}"
        else:
            if relative:
                invalid = str(_relative_paths_error(relative))
    if invalid is not None:
        for key, old in old_values.items():
            setattr(section_obj, key, old)
        # Restoring values through setattr otherwise leaves generated defaults
        # marked explicit, so subsequent profile normalization cannot replace them.
        if fields_set is not None and old_fields_set is not None:
            fields_set.clear()
            fields_set.update(old_fields_set)
        raise ValueError(invalid)
    return old_values


def load_config_overrides(
    config: Mem2MemConfig,
    *,
    migrate: bool = True,
    strict: bool = False,
    require_access: bool = False,
    indexing_profile_context: EmbeddingConfig | None = None,
    _snapshot: _ConfigFileSnapshot | None = None,
    _environ: Mapping[str, str] | None = None,
) -> None:
    """Apply persisted overrides from ~/.memtomem/config.json (if exists).

    Precedence: ``MEMTOMEM_<SECTION>__<FIELD>`` env vars win over
    ``config.json``. If an env var is set for a field, the corresponding
    ``config.json`` entry is skipped so the env-bound value remains in effect.

    Pass ``migrate=False`` to skip the auto-discover legacy migration —
    required for read-only diagnostic surfaces (e.g. ``mm context detect``,
    scope resolution from config) that must not touch disk as a side
    effect (see ``feedback_doctor_no_migration_loader``).

    ``strict=True`` raises :class:`~memtomem.errors.ConfigError` when a
    *section* fails its cross-field validation, instead of keeping the
    pre-override baseline for it. The boundary is deliberate and narrow
    (#2385 item 3): field-level skips — a value outside its
    ``FIELD_CONSTRAINTS`` range, an unknown section or field, a key the
    environment owns — stay tolerant in both modes, because a field an
    upgrade removed must not close the Web write gate. A rejected section is
    different in kind: it silently discards an explicit choice, which is how
    a stale ``embedding.dimension`` could leave a server on
    ``provider="none"``. Note the split is about *where* the error surfaces,
    not about the user's intent: a wrong type in a field with no constraint
    entry reaches section validation and is therefore a section rejection.

    Either way the rejection is appended to the config's load diagnostics
    (:attr:`Mem2MemConfig.load_diagnostics`), so tolerant callers can report
    what they ignored. Entries from a previous ``config.json`` load of the
    same object are replaced, not duplicated.

    ``require_access`` refuses a denied read when the caller needs to choose a write tier.
    ``indexing_profile_context`` optionally supplies a later selected profile
    as an additional indexing-validation fallback. ``_snapshot`` is the
    canonical builder's captured input; omitted, this loader reads its file.
    ``_environ`` is the environment *config* was built from when that is not
    the process's. It cannot be combined with ``migrate``: the migration
    writes ``config.json``, and a list that only a stand-in environment leaves
    to the file is not one to save.
    """
    if _environ is not None and migrate:
        raise ValueError("a load with a given environment cannot migrate config.json")
    _reset_load_diagnostics(config, "config.json")
    snapshot = (
        _snapshot
        if _snapshot is not None
        else _read_config_file(_override_path(), optional=True, require_access=require_access)
    )
    if require_access:
        snapshot.require_access()
    applied = _apply_override_snapshot(
        config,
        snapshot,
        strict=strict,
        indexing_profile_context=indexing_profile_context,
        environ=_environ,
    )
    if applied and migrate:
        # The layers below *config* are the caller's, so a file that changed
        # meanwhile cannot be loaded again here. *config* stays as loaded.
        _migrate_auto_discover_once(config, snapshot)


def _apply_override_snapshot(
    config: Mem2MemConfig,
    snapshot: _ConfigFileSnapshot,
    *,
    strict: bool = False,
    indexing_profile_context: EmbeddingConfig | None = None,
    report: bool = True,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Apply captured sections; projection uses the same rules without reporting."""
    import logging
    import warnings

    from memtomem.errors import ConfigError

    _log = logging.getLogger(__name__)
    _debug = _log.debug if report else _ignore_config_message

    def _warn(msg: str, *args: object) -> None:
        if report and not snapshot.proposed:
            # Keys, values and validator messages come from the file, so the
            # record is display text. Format first so %r keeps its existing
            # representation semantics, as the config.d loader does.
            _log.warning("%s", scrub_text(msg % args))

    if report and isinstance(config, Mem2MemConfig):
        config._override_sets_memory_dirs = False
    path = snapshot.path
    if not snapshot.exists:
        return False
    unusable = snapshot.unusable_reason()
    if unusable is not None and report:
        _record_load_diagnostic(
            config, section=None, path=path, error=unusable, layer="config.json"
        )
    if snapshot.error is not None:
        _warn("Failed to read config overrides from %s: %s", path, snapshot.error)
        return False
    data = snapshot.data
    if not isinstance(data, dict):
        _warn("Config overrides in %s are not a JSON object (ignored)", path)
        return False
    declared_sections = type(config).model_fields
    for section_name, updates in _embedding_first(data):
        # Resolve sections through the declared fields, not ``getattr``:
        # otherwise any attribute name is a "section", so ``model_dump`` or
        # ``load_diagnostics`` in the file resolves to a method/tuple and
        # crashes at ``.model_copy()`` outside the validation handler below.
        section_obj = (
            getattr(config, section_name, None) if section_name in declared_sections else None
        )
        if section_obj is None or not isinstance(updates, dict):
            if section_obj is None and isinstance(updates, dict):
                _warn("Unknown config section '%s' in %s (ignored)", section_name, path)
            elif section_obj is not None:
                if report:
                    _record_load_diagnostic(
                        config,
                        section=section_name,
                        path=path,
                        error=_NOT_AN_OBJECT,
                        layer="config.json",
                    )
                _warn(
                    "Config section '%s' in %s is not a JSON object (ignored)", section_name, path
                )
            continue
        # Snapshot the pre-override section so a cross-field validation
        # failure below can roll the whole section back to its known-good
        # baseline (defaults + any config.d values already applied).
        section_before = section_obj.model_copy(deep=True)
        applied_keys: set[str] = set()
        for key, value in updates.items():
            # Declared fields only: ``hasattr`` also accepts model attributes
            # such as ``model_fields_set``, and assigning one can raise or
            # break the section's field tracking (#3842).
            if key in type(section_obj).model_fields:
                env_var = env_var_owning(section_name, key, environ=environ)
                if env_var is not None:
                    _debug(
                        "Skipping %s.%s from %s: %s is set in environment (env wins)",
                        section_name,
                        key,
                        path,
                        env_var,
                    )
                    continue
                full_key = f"{section_name}.{key}"
                constraint = FIELD_CONSTRAINTS.get(full_key)
                if constraint:
                    try:
                        value = coerce_and_validate(value, constraint, for_write=False)
                    except ValueError as exc:
                        _warn(
                            "Invalid config value for %s in %s: %s (using default)",
                            full_key,
                            path,
                            exc,
                        )
                        continue
                try:
                    setattr(section_obj, key, value)
                    applied_keys.add(key)
                except (TypeError, ValueError) as exc:
                    _warn(
                        "Skipping invalid config override %s.%s: %s",
                        section_name,
                        key,
                        exc,
                    )
        # ``ConfigModel`` sub-configs don't set ``validate_assignment=True``, so
        # the ``@model_validator(mode="after")`` cross-field checks never re-run
        # for the ``setattr`` overrides above. (``section_invariant_error`` above
        # is the same check for the mutation surfaces; this copy stays inline
        # because it also re-emits the captured deprecation warnings.)
        # Re-validate the assembled section
        # so an invariant the validator was written to reject (e.g.
        # ``session_trace.langfuse_enabled`` with no keys, or
        # ``min_chunk_tokens > max_chunk_tokens``) fails loudly instead of
        # slipping through, and re-surface any deprecation the user's own config
        # triggers. On failure, restore the pre-override baseline — cross-field
        # invariants are about field *combinations*, so partial retention isn't
        # meaningful; fall back to known-good as a whole.
        #
        # Commit the validated model, not the raw ``setattr`` intermediate,
        # so persisted JSON cannot leave strings/dicts in typed Path/model
        # fields merely because assignment validation is disabled.
        if applied_keys:
            # ``exclude_defaults`` keeps *untouched* defaulted legacy fields
            # (e.g. ``rerank.top_k``) out of the payload so they don't spuriously
            # re-fire their ``mode="before"`` migration; the ``applied_keys``
            # overlay adds back the keys the user actually set even when their
            # value equals the default, so an explicitly-configured deprecated
            # field still surfaces its warning. ``catch_warnings(record=True)``
            # forces ``simplefilter("always")`` so an ambient ``-W error`` can't
            # turn this internal pass into a crash; captured deprecations are
            # re-emitted via the logger rather than swallowed.
            # warnings=False: a field of the wrong type is reported by the validation
            # below. Pydantic's own warning about it here shows the value (#4379).
            dumped = section_obj.model_dump(warnings=False)
            payload = (
                section_obj.model_dump(exclude_unset=True, warnings=False)
                if section_name in {"embedding", "indexing"}
                else section_obj.model_dump(exclude_defaults=True, warnings=False)
            )
            payload.update({k: dumped[k] for k in applied_keys if k in dumped})
            try:
                with warnings.catch_warnings(record=True) as caught:
                    warnings.simplefilter("always")
                    validated_section = _validate_loaded_section(
                        config,
                        section_name,
                        type(section_obj),
                        payload,
                        dumped,
                        indexing_profile_context=indexing_profile_context,
                    )
            except ValidationError as exc:
                # Restore before reporting, so a caller that catches the
                # strict error is never left holding the half-mutated
                # section the ``setattr`` loop above built.
                setattr(config, section_name, section_before)
                message = validation_error_message(exc, fields=True)
                if report:
                    _record_load_diagnostic(
                        config,
                        section=section_name,
                        path=path,
                        error=message,
                        layer="config.json",
                    )
                if strict or _rejects_a_protection_request(section_name, payload, applied_keys):
                    raise ConfigError(
                        f"Invalid config section [{section_name}] in {path}: {message}"
                    ) from exc
                _warn(
                    "Invalid config section [%s] in %s: %s "
                    "(that file's values for the section are ignored)",
                    section_name,
                    path,
                    message,
                )
            else:
                setattr(config, section_name, validated_section)
                if (
                    section_name == "indexing"
                    and "memory_dirs" in applied_keys
                    and isinstance(config, Mem2MemConfig)
                ):
                    config._override_sets_memory_dirs = True
                for w in caught:
                    # The captured message may describe an auto-migration (e.g.
                    # "migrating rerank.top_k to min_pool"), but this validation
                    # pass does not persist it — the config.json value is used as
                    # set. Clarify so the operator updates the config themselves.
                    _warn(
                        "Config %s [%s] in %s: %s (the typed in-memory config "
                        "applies this migration, but config.json is not "
                        "auto-rewritten — update the replacement field named above)",
                        w.category.__name__,
                        section_name,
                        path,
                        w.message,
                    )

    return True


_CONFIG_D_PATH = Path("~/.memtomem/config.d")


def _config_d_path() -> Path:
    return _CONFIG_D_PATH.expanduser()


def _merge_strategy_for(section_cls: type, field_name: str) -> MergeStrategy | None:
    """Return the ``MergeStrategy`` annotated on a field, or None if scalar."""
    info = (
        section_cls.model_fields.get(field_name) if hasattr(section_cls, "model_fields") else None
    )
    if info is None:
        return None
    for m in info.metadata:
        if isinstance(m, MergeStrategy):
            return m
    return None


def _list_item_type(section_cls: type, field_name: str) -> type | None:
    """Return the element type of a ``list[X]`` field, or ``None`` for scalars.

    Used by the fragment loader to coerce raw JSON dicts into ``BaseModel``
    instances before APPEND dedup, since ``setattr`` on a non-validating
    model won't re-validate the assigned list.
    """
    import typing

    info = (
        section_cls.model_fields.get(field_name) if hasattr(section_cls, "model_fields") else None
    )
    if info is None:
        return None
    args = typing.get_args(info.annotation)
    if not args:
        return None
    item = args[0]
    return item if isinstance(item, type) else None


def _dedup_key(item: object) -> object:
    """Stable equality key for APPEND dedup.

    Normalises Path to its string form and dict/BaseModel to a recursively
    sorted tuple form so that ``list[dict]`` and ``list[BaseModel]`` fields
    (e.g. ``NamespaceConfig.rules``) can be deduped across a native default
    list and raw JSON fragment entries.
    """
    if isinstance(item, Path):
        return str(item)
    if isinstance(item, BaseModel):
        return _dedup_key(item.model_dump(mode="json"))
    if isinstance(item, dict):
        return tuple(sorted((k, _dedup_key(v)) for k, v in item.items()))
    if isinstance(item, list):
        return tuple(_dedup_key(x) for x in item)
    return item


def load_config_d(
    config: Mem2MemConfig,
    *,
    quiet: bool = False,
    strict: bool = False,
    require_access: bool = False,
    indexing_profile_context: EmbeddingConfig | None = None,
    _snapshots: Iterable[_ConfigFileSnapshot] | None = None,
    _environ: Mapping[str, str] | None = None,
) -> None:
    """Apply fragments from ``~/.memtomem/config.d/*.json`` (if dir exists).

    Intended for administrator-managed or external integration fragments that
    need a reversible layer. ``mm init`` itself writes ``config.json`` and
    does not create client fragments. Each fragment is a partial
    ``Mem2MemConfig`` JSON. Fragments are applied in lexicographic filename
    order. For each field:

    - If ``MEMTOMEM_<SECTION>__<FIELD>`` env var is set → skip (env wins).
    - If scalar → last fragment wins.
    - If ``list[*]`` with ``APPEND`` strategy → values concatenated,
      duplicates removed (first-seen order preserved).
    - If ``list[*]`` with ``REPLACE`` strategy → last fragment wins; prior
      list (incl. defaults) is discarded.

    ``~/.memtomem/config.json`` is a separate layer applied *after* fragments
    (see ``load_config_overrides``); that file remains a full REPLACE-on-set
    for every field so the ``mm init`` wizard keeps unambiguous user-override
    semantics.

    ``quiet=True`` suppresses *warning* output only — used by
    ``build_comparand`` which calls this on every save and would
    otherwise repeat "malformed fragment" / "unknown section" messages
    for every PATCH. Exceptions that represent real errors still raise
    (pydantic validation etc. are already caught + logged here, not
    raised, so this toggle is purely about log noise).

    ``strict=True`` turns every one of those skips into a
    :class:`ConfigFragmentError`. A caller that *acts on the difference*
    between two loads — the MCP server reconciling its watched roots (#2186)
    — cannot tell a skipped fragment from a user who deleted what it declared,
    so for that caller a fragment it cannot fully apply has to fail the whole
    load rather than quietly yield a config missing part of itself.

    ``require_access`` refuses a denied read when the caller needs to choose a write tier.
    ``indexing_profile_context`` supplies the canonical builder's final
    profile as an additional indexing-validation fallback. ``_snapshots``
    shares that build's reads. Without either, direct callers retain their
    current-profile validation and read only config.d. ``_environ`` is the
    environment *config* was built from when that is not the process's.
    """
    _reset_load_diagnostics(config, "config.d")
    snapshots = (
        _snapshots
        if _snapshots is not None
        else _read_config_fragments(_config_d_path(), require_access=require_access)
    )
    _apply_config_fragments(
        config,
        snapshots,
        quiet=quiet,
        strict=strict,
        require_access=require_access,
        indexing_profile_context=indexing_profile_context,
        environ=_environ,
    )


def _apply_config_fragments(
    config: Mem2MemConfig,
    snapshots: Iterable[_ConfigFileSnapshot],
    *,
    quiet: bool = False,
    strict: bool = False,
    require_access: bool = False,
    indexing_profile_context: EmbeddingConfig | None = None,
    report: bool = True,
    environ: Mapping[str, str] | None = None,
) -> None:
    """Apply captured fragments, preserving section transactions and diagnostics."""
    import logging

    from memtomem.errors import ConfigFragmentError

    _log = logging.getLogger(__name__)
    _debug = _log.debug if report else _ignore_config_message

    def _warn(msg: str, *args: object, fragment_path: Path) -> None:
        if strict:
            raise ConfigFragmentError(msg % args)
        if report and not quiet:
            # This record's message is display text. Keep the exact filename
            # separately for structured handlers: scrub_text is not reversible.
            # Format first so %r keeps its existing representation semantics.
            _log.warning(
                "%s",
                scrub_text(msg % args),
                extra={"config_fragment_path": str(fragment_path)},
            )

    declared_sections = type(config).model_fields
    for snapshot in snapshots:
        if require_access:
            snapshot.require_access()
        path = snapshot.path
        # Before ``_warn``, which raises in strict mode.
        unusable = snapshot.unusable_reason()
        if unusable is not None and report:
            _record_load_diagnostic(
                config, section=None, path=path, error=unusable, layer="config.d"
            )
        if snapshot.error is not None:
            _warn("Failed to read config fragment %s: %s", path, snapshot.error, fragment_path=path)
            continue
        data = snapshot.data
        if not isinstance(data, dict):
            _warn("Config fragment %s is not a JSON object (ignored)", path, fragment_path=path)
            continue
        for section_name, updates in _embedding_first(data):
            # Declared fields only — see the same gate in
            # ``load_config_overrides`` for why ``getattr`` alone is unsafe.
            section_obj = (
                getattr(config, section_name, None) if section_name in declared_sections else None
            )
            if section_obj is None or not isinstance(updates, dict):
                if section_obj is None and isinstance(updates, dict):
                    _warn(
                        "Unknown config section '%s' in %s (ignored)",
                        section_name,
                        path,
                        fragment_path=path,
                    )
                elif section_obj is not None:
                    if report:
                        _record_load_diagnostic(
                            config,
                            section=section_name,
                            path=path,
                            error=_NOT_AN_OBJECT,
                            layer="config.d",
                        )
                    _warn(
                        "Config section '%s' in %s is not a JSON object (ignored)",
                        section_name,
                        path,
                        fragment_path=path,
                    )
                continue
            section_cls = type(section_obj)
            section_before = section_obj.model_copy(deep=True)
            touched: set[str] = set()
            for key, value in updates.items():
                if key not in section_cls.model_fields:
                    _warn(
                        "Unknown config field '%s.%s' in %s (ignored)",
                        section_name,
                        key,
                        path,
                        fragment_path=path,
                    )
                    continue
                env_var = env_var_owning(section_name, key, environ=environ)
                if env_var is not None:
                    _debug(
                        "Skipping %s.%s from %s: %s is set (env wins)",
                        section_name,
                        key,
                        path,
                        env_var,
                    )
                    continue
                strategy = _merge_strategy_for(section_cls, key)
                if strategy is not None and strategy.mode == "append":
                    if not isinstance(value, list):
                        if section_name == "indexing" and key == _PROTECTION_FIELD:
                            # Fail closed here too, for the same reason the
                            # section-level arm below does: skipping a malformed
                            # protection request leaves the process running with
                            # no protection, which is the outcome the operator
                            # was trying to prevent. This skip happens *before*
                            # section validation, so that arm never sees it.
                            from memtomem.errors import ConfigError

                            raise ConfigError(
                                f"Invalid config section [{section_name}] in {path}: "
                                f"{key} must be a list of directories, got "
                                f"{type(value).__name__}"
                            )
                        _warn(
                            "Expected list for %s.%s in %s (got %s); skipping",
                            section_name,
                            key,
                            path,
                            type(value).__name__,
                            fragment_path=path,
                        )
                        continue
                    current = list(getattr(section_obj, key))
                    item_type = _list_item_type(section_cls, key)
                    coerce = (
                        item_type
                        if item_type is not None
                        and isinstance(item_type, type)
                        and issubclass(item_type, BaseModel)
                        else None
                    )
                    seen = {_dedup_key(x) for x in current}
                    for item in value:
                        if coerce is not None and isinstance(item, dict):
                            try:
                                item = coerce.model_validate(item)
                            except Exception as exc:
                                _warn(
                                    "Skipping invalid %s.%s entry in %s: %s",
                                    section_name,
                                    key,
                                    path,
                                    exc,
                                    fragment_path=path,
                                )
                                continue
                        k = _dedup_key(item)
                        if k not in seen:
                            current.append(item)
                            seen.add(k)
                    try:
                        setattr(section_obj, key, current)
                        touched.add(key)
                    except (TypeError, ValueError) as exc:
                        _warn(
                            "Skipping invalid fragment merge %s.%s from %s: %s",
                            section_name,
                            key,
                            path,
                            exc,
                            fragment_path=path,
                        )
                else:
                    try:
                        # Plain ``setattr`` skips pydantic validation (no
                        # ``validate_assignment``), so fields with a canonical
                        # constraint validator (#2094) must be checked here —
                        # otherwise a fragment smuggles in what ``mm config
                        # set`` and the web PATCH reject.
                        fragment_constraint = FIELD_CONSTRAINTS.get(f"{section_name}.{key}")
                        fragment_validator = (
                            fragment_constraint.get("validator") if fragment_constraint else None
                        )
                        if callable(fragment_validator):
                            fragment_validator(value)
                        setattr(section_obj, key, value)
                        touched.add(key)
                    except (TypeError, ValueError) as exc:
                        _warn(
                            "Skipping invalid fragment value %s.%s from %s: %s",
                            section_name,
                            key,
                            path,
                            exc,
                            fragment_path=path,
                        )
            if not touched:
                continue

            # Treat one section in one fragment as a transaction.  Cross-field
            # validators see the assembled result, and only the typed model is
            # committed.  A malformed section therefore cannot partially
            # mutate live startup configuration.
            # warnings=False: a field of the wrong type is reported by the validation
            # below. Pydantic's own warning about it here shows the value (#4379).
            dumped = section_obj.model_dump(warnings=False)
            payload = (
                section_obj.model_dump(exclude_unset=True, warnings=False)
                if section_name in {"embedding", "indexing"}
                else section_obj.model_dump(exclude_defaults=True, warnings=False)
            )
            payload.update({key: dumped[key] for key in touched if key in dumped})
            try:
                validated_section = _validate_loaded_section(
                    config,
                    section_name,
                    section_cls,
                    payload,
                    dumped,
                    indexing_profile_context=indexing_profile_context,
                )
            except (TypeError, ValueError, ValidationError) as exc:
                setattr(config, section_name, section_before)
                # ``validation_error_message`` reads ``.errors()``, which only
                # a pydantic ``ValidationError`` has; the bare TypeError /
                # ValueError arms reach here too.
                message = (
                    validation_error_message(exc, fields=True)
                    if isinstance(exc, ValidationError)
                    else str(exc)
                )
                if report:
                    _record_load_diagnostic(
                        config,
                        section=section_name,
                        path=path,
                        error=message,
                        layer="config.d",
                    )
                if _rejects_a_protection_request(section_name, payload, touched):
                    from memtomem.errors import ConfigError

                    raise ConfigError(
                        f"Invalid config section [{section_name}] in {path}: {message}"
                    ) from exc
                _warn(
                    "Invalid config section [%s] in %s: %s",
                    section_name,
                    path,
                    exc,
                    fragment_path=path,
                )
                continue
            setattr(config, section_name, validated_section)


# Typed vocabulary for provider-dir classification. ``ProviderCategory``
# enumerates every category a ``memory_dir`` can be classified as;
# ``ProviderName`` enumerates every vendor tag attached to a category.
# Both are the *single source of truth* — ``_VALID_PROVIDER_CATEGORIES``
# and ``_VALID_PROVIDERS`` are derived at module load via ``get_args``
# so the frozensets can never drift from the ``Literal`` types mypy
# sees at call sites. See RFC #304 Phase 1.
ProviderCategory = Literal["user", "claude-memory", "claude-plans", "codex"]
ProviderName = Literal["user", "claude", "openai"]

# Two-bucket classification on top of ``ProviderCategory`` so the Web UI's
# Sources page can split entries between agent/user memory and arbitrary
# RAG-style folders. ``categorize_memory_dir`` already separates known
# provider layouts from the catch-all ``"user"`` bucket; this further
# splits ``"user"`` by a path-segment heuristic so a folder named
# ``~/memories/`` or ``~/Documents/memory/`` lands with the agent memory
# instead of the general indexed folders. Heuristic — pattern-only, no
# persisted override.
MemoryDirKind = Literal["memory", "general"]

# Path segments that, when present anywhere in a ``user``-category dir,
# flip its kind to ``"memory"``. Frozen so the test fixture and runtime
# both walk the same set. Edits here are user-visible classification
# changes — bump the unit-test coverage at the same time.
_USER_MEMORY_SEGMENTS: frozenset[str] = frozenset({"memory", "memories"})

# Single source of truth for provider-dir classification. Each row ties a
# category name to the regex that recognises paths in that category. The
# Web UI's ``/api/memory-dirs/status`` response carries the resulting
# ``category`` field so the client does not maintain a parallel regex.
_PROVIDER_CATEGORY_PATTERNS: tuple[tuple[ProviderCategory, re.Pattern[str]], ...] = (
    ("claude-memory", re.compile(r"/\.claude/projects/[^/]+/memory/?$")),
    ("claude-plans", re.compile(r"/\.claude/plans/?$")),
    ("codex", re.compile(r"/\.codex/memories/?$")),
)

# Derived from ``ProviderCategory`` — do NOT edit independently. Adding a
# new category means adding it to the ``Literal`` above; the frozenset
# (and mypy's exhaustiveness checking at call sites) picks it up for
# free. Until RFC #304 decides a deeper hierarchy, any change here
# requires a coordinated update to the pattern table + pin tests.
# Mirrors the ``_VALID_PRESET_PLACEHOLDERS`` pattern in ``cli/init_cmd.py``.
_VALID_PROVIDER_CATEGORIES: frozenset[str] = frozenset(get_args(ProviderCategory))

_VOCABULARY_LOCK_MESSAGE = (
    "Provider category patterns changed without updating the "
    "ProviderCategory Literal. See RFC #304 before adding categories."
)

assert ({cat for cat, _ in _PROVIDER_CATEGORY_PATTERNS} | {"user"}) == _VALID_PROVIDER_CATEGORIES, (
    _VOCABULARY_LOCK_MESSAGE
)

# Vendor tag for each category. Exposed on ``memory_dir_stats()`` entries so
# the Web UI can render a two-level vendor → product tree without duplicating
# the category→vendor map in JS. RFC #304 Phase 1 — see plan #314 resolution.
_CATEGORY_TO_PROVIDER: dict[ProviderCategory, ProviderName] = {
    "user": "user",
    "claude-memory": "claude",
    "claude-plans": "claude",
    "codex": "openai",
}

# Derived from ``ProviderName`` — same discipline as ``_VALID_PROVIDER_CATEGORIES``.
_VALID_PROVIDERS: frozenset[str] = frozenset(get_args(ProviderName))

_PROVIDER_VOCABULARY_LOCK_MESSAGE = (
    "Provider vocabulary changed without updating _VALID_PROVIDERS. "
    "See RFC #304 before adding providers."
)

# Distinct message for the key-axis drift: when this assert fires the
# category vocabulary itself is fine — what's out of sync is the tag
# mapping, so point the contributor at the right file instead of
# re-reading ``_VALID_PROVIDER_CATEGORIES``.
_CATEGORY_TO_PROVIDER_KEY_DRIFT_MESSAGE = (
    "_CATEGORY_TO_PROVIDER keys out of sync with _VALID_PROVIDER_CATEGORIES. "
    "Add or remove the matching key in _CATEGORY_TO_PROVIDER. See RFC #304."
)

# Paired asserts: keys mirror the category vocabulary, values mirror the
# provider vocabulary. Without the value-side lock a future
# ``_CATEGORY_TO_PROVIDER["skills"] = "anthropic"`` would add a new provider
# silently; #313 locks the category axis only.
assert set(_CATEGORY_TO_PROVIDER.keys()) == _VALID_PROVIDER_CATEGORIES, (
    _CATEGORY_TO_PROVIDER_KEY_DRIFT_MESSAGE
)
assert set(_CATEGORY_TO_PROVIDER.values()) == _VALID_PROVIDERS, _PROVIDER_VOCABULARY_LOCK_MESSAGE

# Derived from ``_PROVIDER_CATEGORY_PATTERNS`` — do NOT edit independently.
# Add a new pattern row above and this tuple picks it up automatically.
# Excludes ``"user"`` by design (user dirs have no pattern; they fall
# through :func:`categorize_memory_dir`'s default).
PROVIDER_DIR_CATEGORIES: tuple[ProviderCategory, ...] = tuple(
    cat for cat, _ in _PROVIDER_CATEGORY_PATTERNS
)


def provider_for_category(category: str) -> ProviderName:
    """Return the vendor tag for a ``memory_dir`` category.

    Consumed by :func:`~memtomem.indexing.engine.memory_dir_stats` so the
    Web UI can group entries by vendor. Unknown categories fall back to
    ``"user"`` — mirrors :func:`categorize_memory_dir`'s user-default.
    Accepts ``str`` (not ``ProviderCategory``) so callers can pass
    server-supplied strings without narrowing first.
    """
    return _CATEGORY_TO_PROVIDER.get(cast(ProviderCategory, category), "user")


def categorize_memory_dir(path: str | Path) -> ProviderCategory:
    """Return the category for a ``memory_dir`` path.

    Returns one of ``ProviderCategory``'s literal values, defaulting to
    ``"user"`` for anything that doesn't match a known provider layout.
    Classification only — does not check existence or validity. Matching
    normalizes separators to forward slashes first, so POSIX, Windows,
    UNC, and mixed-separator strings hit the same provider patterns.
    """
    s = str(path).replace("\\", "/").rstrip("/")
    for cat, pat in _PROVIDER_CATEGORY_PATTERNS:
        if pat.search(s):
            return cat
    return "user"


# ── Provider index-file conventions ─────────────────────────────────
# Per-category rules for the agent-managed index/TOC file that lives
# inside a memory dir. ``index_file`` is the table-of-contents the agent
# maintains and loads into its context each session (e.g. Claude Code's
# ``MEMORY.md``). ``exclude_filenames`` are meta files that must never be
# indexed as searchable content: the TOC is just pointers, so indexing it
# surfaces a high-score duplicate on every query, and READMEs are
# how-to-read meta. Centralized here (previously hardcoded in
# ``cli/ingest_cmd.py``) so EVERY index path — ``mm ingest``, the general
# engine walk, the file watcher, and ``mm purge`` — honors one set.
@dataclass(frozen=True)
class ProviderIndexConvention:
    """Index-file convention for a single :data:`ProviderCategory`."""

    index_file: str | None
    exclude_filenames: frozenset[str]


_PROVIDER_INDEX_CONVENTIONS: dict[ProviderCategory, ProviderIndexConvention] = {
    "user": ProviderIndexConvention(index_file=None, exclude_filenames=frozenset()),
    "claude-memory": ProviderIndexConvention(
        index_file="MEMORY.md",
        exclude_filenames=frozenset({"MEMORY.md", "README.md"}),
    ),
    "claude-plans": ProviderIndexConvention(index_file=None, exclude_filenames=frozenset()),
    "codex": ProviderIndexConvention(index_file=None, exclude_filenames=frozenset({"README.md"})),
}

# Lock: every category must declare a convention. Mirrors the
# ``_PROVIDER_CATEGORY_PATTERNS`` vocabulary lock above — adding a category
# to the ``ProviderCategory`` Literal without a convention here trips at
# import, not silently at the first index of the new provider's dir.
_INDEX_CONVENTION_LOCK_MESSAGE = (
    "_PROVIDER_INDEX_CONVENTIONS keys out of sync with ProviderCategory. "
    "Add the matching convention when adding a category. See RFC #304."
)
assert set(_PROVIDER_INDEX_CONVENTIONS.keys()) == _VALID_PROVIDER_CATEGORIES, (
    _INDEX_CONVENTION_LOCK_MESSAGE
)


def index_excluded_filenames(category: str) -> frozenset[str]:
    """Filenames never indexed as content for a ``memory_dir`` *category*.

    Accepts ``str`` (not ``ProviderCategory``) so callers can pass the
    result of :func:`categorize_memory_dir` without narrowing. Unknown
    categories return the empty set (index everything).
    """
    conv = _PROVIDER_INDEX_CONVENTIONS.get(cast(ProviderCategory, category))
    return conv.exclude_filenames if conv else frozenset()


def provider_index_file(category: str) -> str | None:
    """The agent-managed index/TOC filename for *category*, or ``None``.

    Companion to :func:`index_excluded_filenames` — consumed by the
    memory-index doctor to locate the per-provider hot-cache index.
    """
    conv = _PROVIDER_INDEX_CONVENTIONS.get(cast(ProviderCategory, category))
    return conv.index_file if conv else None


# Pattern matchers for project-tier scope dirs. ``project_local`` MUST
# precede ``project_shared`` here because ``.local`` is a strict suffix
# of ``memories`` after the leading-dir match — match the more specific
# pattern first. Anchors require the directory to live directly under a
# ``.memtomem/`` ancestor; nested paths like
# ``<X>/foo/.memtomem/memories/bar.md`` still classify correctly because
# we walk up from ``<X>/foo`` to its ``.memtomem`` ancestor.
_PROJECT_SCOPE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("project_local", re.compile(r"/\.memtomem/memories\.local(?:/|$)")),
    ("project_shared", re.compile(r"/\.memtomem/memories(?:/|$)")),
)
# Lookahead keeps the trailing ``/`` available as the start of a deeper nested
# marker (e.g. ``/.memtomem/memories/.memtomem/memories.local``).
_PROJECT_SCOPE_INNERMOST_RE = re.compile(r"/\.memtomem/(memories\.local|memories)(?=/|$)")


def _innermost_project_marker(path: str | Path) -> tuple[str, Path] | None:
    """Return ``(scope, project_root)`` for the innermost canonical marker in ``path``."""
    raw = str(path)
    s = raw.replace("\\", "/").rstrip("/")
    last: re.Match[str] | None = None
    for m in _PROJECT_SCOPE_INNERMOST_RE.finditer(s):
        if m.start() > 0:
            last = m
    if last is None:
        return None
    scope = "project_local" if last.group(1) == "memories.local" else "project_shared"
    return (scope, Path(raw[: last.start()]))


def _leftmost_project_marker(s: str, path: str | Path) -> tuple[str, Path] | None:
    """Return ``(scope, project_root)`` using ``_PROJECT_SCOPE_PATTERNS`` order."""
    for scope_name, pat in _PROJECT_SCOPE_PATTERNS:
        m = pat.search(s)
        if m is None:
            continue
        memtomem_idx = m.start()
        if memtomem_idx <= 0:
            continue
        return (scope_name, Path(str(path)[:memtomem_idx]))
    return None


def registered_root_tier(root: Path) -> str | None:
    """The tier ``root`` names by its innermost canonical marker, or ``None``."""
    marker = _innermost_project_marker(root)
    return None if marker is None else marker[0]


def resolve_registered_project_dir(d: Path | str) -> Path:
    """One ``project_memory_dirs`` entry resolved, for judging project scope.

    Raises :class:`~memtomem.errors.ProjectDirUnavailable` when the entry is a
    symlink loop (#3987): following its configured spelling or its resolution
    fails as a loop does, or Python 3.12's ``resolve()`` raises for one. Which
    project a looping entry belonged to is not inferred — its resolution can
    leave the ``.memtomem`` spelling and drop the registration, and a context
    of ``None`` under an explicit scope filter reads every project's rows — so
    the judgement refuses. The error names no path, and the 3.12 error, which
    does, is suppressed as its context, so a logged traceback does not print it.
    Another resolution error propagates as before, and so does a ``~user`` that
    cannot be expanded.
    """
    from memtomem.errors import ProjectDirUnavailable
    from memtomem.storage.sqlite_helpers import is_link_loop

    spelled = Path(str(d)).expanduser()
    if is_link_loop(spelled):
        raise ProjectDirUnavailable()
    try:
        resolved = spelled.resolve()
    except RuntimeError:
        raise ProjectDirUnavailable() from None
    # Both again after resolving: a link that starts looping between the first
    # probe and ``resolve()`` can be erased from the result by a ``..`` after
    # it, so the resolution alone may look healthy. A relink after this point
    # is not seen, as for any path check.
    if is_link_loop(spelled) or is_link_loop(resolved):
        raise ProjectDirUnavailable()
    return resolved


def resolve_project_memory_dirs(dirs: Iterable[Path | str]) -> frozenset[Path]:
    """Resolve the registered project roots once, for a batch of
    :func:`classify_scope` calls that share one config.

    Raises :class:`~memtomem.errors.ProjectDirUnavailable` for a looping entry
    (:func:`resolve_registered_project_dir`).
    """
    return frozenset(resolve_registered_project_dir(d) for d in dirs)


def classify_scope(
    path: str | Path,
    project_memory_dirs: Iterable[Path | str] | None = None,
    *,
    resolved_roots: frozenset[Path] | None = None,
    resolved: bool = False,
) -> tuple[str, Path | None]:
    """Classify ``path`` into a scope tier and project root (ADR-0011).

    Returns ``(scope, project_root)`` where:

    - ``scope`` is one of ``"user"`` (default) / ``"project_shared"`` /
      ``"project_local"`` (matches ``TargetScope`` from ADR-0010).
    - ``project_root`` is the absolute ``<X>`` such that the path lives
      under ``<X>/.memtomem/...``, or ``None`` for user scope.

    Matching is path-pattern-based; the path is **not** required to exist.
    Caller passes the configured ``project_memory_dirs`` so we can refuse
    to classify a project_* path that has not been registered (defense
    against unregistered project trees being silently picked up by the
    indexer). When ``project_memory_dirs`` and ``resolved_roots`` are both
    ``None``, registration is not enforced — used by lower-level callers that
    already gate on the config field separately.

    ``resolved_roots`` is the same registration list already passed through
    :func:`resolve_project_memory_dirs`. A caller classifying many paths
    passes it so the roots are resolved once rather than once per path. When
    given, it wins over ``project_memory_dirs``, and an empty set still
    enforces registration: every project-shaped path comes back ``user``.

    ``resolved=True`` says ``path`` is already the resolution the caller judges
    under: the registration check compares it as given instead of resolving it
    again, so a leaf replaced by a symlink since that resolution is not followed
    (#3191). The registered roots are still resolved here.
    """
    s = str(path).replace("\\", "/").rstrip("/")
    if not any(m.start() > 0 for m in _PROJECT_SCOPE_INNERMOST_RE.finditer(s)):
        return ("user", None)
    registered_roots = resolved_roots
    if registered_roots is None and project_memory_dirs is not None:
        registered_roots = resolve_project_memory_dirs(project_memory_dirs)
    if registered_roots is not None:
        if resolved:
            resolved_path = Path(str(path))
        else:
            try:
                resolved_path = Path(str(path)).expanduser().resolve()
            except OSError:
                resolved_path = Path(str(path))
        # Pick the deepest matching registered root component-for-component
        # (case/Unicode aliases stay ``user`` here so they cannot key one file
        # twice; #3980). That root's own innermost tier marker decides the
        # scope, so a ``project_shared`` tier registered inside a
        # ``project_local`` tier classifies as ``project_shared``.
        matching = [
            r
            for r in registered_roots
            if resolved_path == r or _is_strictly_under(resolved_path, r)
        ]
        if not matching:
            return ("user", None)
        owner = max(matching, key=lambda r: len(r.parts))
        owned = _innermost_project_marker(owner)
        if owned is not None:
            return owned
        fallback = _leftmost_project_marker(s, path)
        return fallback if fallback is not None else ("user", None)
    innermost = _innermost_project_marker(path)
    return innermost if innermost is not None else ("user", None)


def _is_strictly_under(child: Path, parent: Path) -> bool:
    """Return True iff ``child`` is at or below ``parent`` (resolved both)."""
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def memory_dir_kind(path: str | Path) -> MemoryDirKind:
    """Classify a ``memory_dir`` as ``"memory"`` vs ``"general"``.

    Splits the configured dir list into two semantic buckets so the Web
    UI Sources page can show agent/user memory and arbitrary indexed
    folders in separate views without persisting a side table. Layered
    on top of :func:`categorize_memory_dir`:

    - Any non-``"user"`` category (claude-memory, claude-plans, codex…)
      is unambiguously memory.
    - A ``"user"``-category dir flips to memory when any path segment is
      ``"memory"`` or ``"memories"`` — covers the common
      ``~/memories/`` layout. Segment match is case-insensitive so
      ``/Users/X/Memories`` (which exists on macOS' case-insensitive
      APFS) classifies the same as ``/Users/X/memories``. Heuristic, so
      it intentionally over-includes paths like
      ``~/Library/Caches/<app>/memory/`` or ``~/projects/foo/memory/``;
      the cost is showing them in the Memory view instead of General.
      Future PR can add an explicit ``memory_dirs[i].kind`` override on
      top.
    """
    if categorize_memory_dir(path) != "user":
        return "memory"
    parts = Path(str(path)).parts
    if any(p.lower() in _USER_MEMORY_SEGMENTS for p in parts):
        return "memory"
    return "general"


def _detect_provider_dirs() -> dict[str, list[Path]]:
    """Group canonical provider memory dirs by category for wizard prompting.

    Each category maps to zero or more existing directories. Empty
    categories are still present as ``[]`` so callers can render
    "(none found)" deterministically. Discovered paths are classified
    via :func:`categorize_memory_dir` so discovery and classification
    stay locked to the same pattern table.

    Categories (verified against official docs):

    - ``claude-memory``: ``~/.claude/projects/<project>/memory/`` per-project
      auto-memory (https://code.claude.com/docs/en/memory). Subdirs without
      any ``*.md`` files are skipped to avoid pulling in empty session
      scaffolding from projects Claude visited but never wrote memory for.
    - ``claude-plans``: ``~/.claude/plans/`` (local convention, not in
      official docs but commonly used for plan-mode artifacts).
    - ``codex``: ``~/.codex/memories/``
      (https://learn.chatgpt.com/docs/customization/memories).

    Gemini CLI is intentionally excluded: its memory surface is the single
    file ``~/.gemini/GEMINI.md`` (doesn't fit the directory abstraction)
    and the parent directory contains secrets like ``oauth_creds.json``.
    Use ``mm ingest gemini-memory`` for one-shot Gemini import instead.
    """
    grouped: dict[str, list[Path]] = {cat: [] for cat in PROVIDER_DIR_CATEGORIES}

    def _bucket(p: Path) -> None:
        cat = categorize_memory_dir(p)
        if cat in grouped:
            grouped[cat].append(p)

    claude_projects = Path("~/.claude/projects").expanduser()
    if claude_projects.is_dir():
        for project in sorted(claude_projects.iterdir()):
            if not project.is_dir():
                continue
            mem = project / "memory"
            if mem.is_dir() and any(mem.glob("*.md")):
                _bucket(mem)

    plans = Path("~/.claude/plans").expanduser()
    if plans.is_dir():
        _bucket(plans)

    codex = Path("~/.codex/memories").expanduser()
    if codex.is_dir():
        _bucket(codex)

    return grouped


def _canonical_provider_dirs() -> list[Path]:
    """Flat list of all canonical provider dirs that exist on this machine.

    Used by the legacy ``auto_discover`` migration. The wizard uses
    :func:`_detect_provider_dirs` directly so it can group prompts by
    category. See that function's docstring for scope rationale.
    """
    grouped = _detect_provider_dirs()
    return [d for cat in PROVIDER_DIR_CATEGORIES for d in grouped[cat]]


def _has_ignored_fragment_for_indexing(config: object) -> bool:
    """Whether a ``config.d`` fragment's ``indexing`` values (or whole file) were ignored."""
    return any(
        entry.layer == "config.d" and entry.section in (None, "indexing")
        for entry in getattr(config, "load_diagnostics", ())
    )


@dataclass
class _AutoDiscoverMigration:
    """What the migration adds to a config loaded from *snapshot*, not yet applied."""

    snapshot: _ConfigFileSnapshot
    new_dirs: list[Path]
    protected_count: int
    #: Set by the save: the mtime of the file it wrote.
    saved_mtime_ns: int | None = None


def _migrate_auto_discover_once(config: Mem2MemConfig, snapshot: _ConfigFileSnapshot) -> bool:
    """One-shot migration from legacy ``indexing.auto_discover`` to explicit
    ``memory_dirs`` entries.

    Releases 0.1.11 and earlier ran ``ensure_auto_discovered_dirs`` on every
    startup to silently append three provider home dirs (``~/.claude/projects``,
    ``~/.gemini``, ``~/.codex/memories``) whenever the flag was True. That
    was both too wide (transcripts + secrets) and too quiet (no opt-in
    surface). The replacement is a wizard step in ``mm init`` that picks
    canonical provider memory dirs explicitly.

    For existing installs with the legacy flag still True, this helper:

    1. Enumerates :func:`_canonical_provider_dirs` (narrowed scope).
    2. Appends each one not already in ``memory_dirs``, except those that
       overlap a ``read_only_memory_dirs`` entry. With both saved, the next
       load can fail or ignore this file's ``indexing`` section (#4524).
    3. Persists the result to ``~/.memtomem/config.json`` (atomic write)
       so subsequent startups see the explicit entries and skip migration.
    4. Applies it to *config*, with ``auto_discover`` False.

    *snapshot* is the ``config.json`` that *config* was loaded from. Returns
    False when the file may have changed since: the result was computed from
    the old content, so neither the file nor *config* gets it, and a caller that
    can should load again. A later load migrates a file that is still there (#4570).

    Brand-new installs (no ``config.json`` yet) skip migration: the wizard
    is the only path that adds provider dirs there. The flag's deprecated
    True default still applies in-memory but never triggers without a
    config.json on disk to update — startup runtime no longer reads it.

    Entries that an environment variable hides count as protected too: they
    apply again once it is unset. The migration waits, flag and file unchanged,
    while they cannot be read or overlap the list in use, which it would save.
    """
    migration = _plan_auto_discover_migration(config, snapshot)
    if migration is None:
        return True
    outcome = _persist_auto_discover_migration(migration, config)
    return _apply_auto_discover_migration(migration, config, outcome)


def _plan_auto_discover_migration(
    config: Mem2MemConfig, snapshot: _ConfigFileSnapshot
) -> _AutoDiscoverMigration | None:
    """Steps 1 and 2 of :func:`_migrate_auto_discover_once`; ``None`` when nothing is to be saved.

    Runs on the thread that loads the config: it can build a second one, and the
    loaders swap the process-wide warning filters.
    """
    if not config.indexing.auto_discover:
        return None  # already migrated, or explicitly opted out
    if "indexing" in rejected_sections(config):
        # The flag and the list are what was left without the rejected section,
        # so migrating would write them over the user's own (#4363).
        return None
    if env_var_owning("indexing", "memory_dirs") is not None:
        # The list is the variable's, not the file's. Leave the flag set, so a
        # load without the variable migrates the saved list (#4388).
        return None
    if not snapshot.exists or snapshot.unusable_reason() is not None:
        # Fresh install (the wizard handles provider dirs explicitly), or a
        # file that gave *config* nothing to migrate.
        return None

    import logging

    from memtomem.config_signature import _build_config
    from memtomem.errors import ConfigError
    from memtomem.storage.sqlite_helpers import roots_overlap

    _log = logging.getLogger(__name__)
    bare, variables = environment_without_indexing_fields(os.environ, {_PROTECTION_FIELD})
    names = " and ".join(variables)
    hidden: list[Path] = []
    try:
        if variables:
            hidden = _build_config(
                quiet=True,
                strict_overrides=False,
                validate_profile=False,
                _override_snapshot=snapshot,
                _environ=bare,
            ).indexing.read_only_memory_dirs
    except (ConfigError, OSError, RuntimeError, ValueError) as exc:
        # Paths and validator messages come from the files.
        _log.warning(
            "%s",
            scrub_text(
                "Skipped the auto_discover migration: the saved read_only_memory_dirs "
                f"cannot be read without {names}: {exc}"
            ),
        )
        return None
    if any(roots_overlap(d, entry) for d in config.indexing.memory_dirs for entry in hidden):
        _log.warning(
            "Skipped the auto_discover migration: memory_dirs overlaps a saved "
            "read_only_memory_dirs entry that %s replaces",
            names,
        )
        return None

    existing = {Path(d).expanduser().resolve() for d in config.indexing.memory_dirs}
    found = [d for d in _canonical_provider_dirs() if d.expanduser().resolve() not in existing]
    protected = [*config.indexing.read_only_memory_dirs, *hidden]
    new_dirs = [d for d in found if not any(roots_overlap(d, entry) for entry in protected)]

    if not getattr(
        config, "_override_sets_memory_dirs", False
    ) and _has_ignored_fragment_for_indexing(config):
        # A config.d fragment's indexing section (or whole file) was ignored and
        # config.json did not supply memory_dirs. Keep discovered directories in
        # memory for this load, but leave auto_discover set and skip writing
        # config.json so the default list does not shadow the fragment once it
        # is fixed (#4436). A later save compares with the list kept here.
        config.indexing.memory_dirs.extend(new_dirs)
        config._deferred_memory_dirs = tuple(config.indexing.memory_dirs)
        return None

    # Persist the full post-migration memory_dirs list (factory default + any
    # pre-existing entries + newly discovered dirs) so that the explicit
    # config.json layer reflects the same effective list the migration applies
    # in-memory. Without the full list we'd persist only ``new_dirs``,
    # the REPLACE-on-set semantics of the config.json layer would drop the
    # factory default on the next load, and users would lose
    # ``~/.memtomem/memories`` silently.
    return _AutoDiscoverMigration(snapshot, new_dirs, protected_count=len(found) - len(new_dirs))


def _apply_auto_discover_migration(
    migration: _AutoDiscoverMigration,
    config: Mem2MemConfig,
    outcome: Literal["saved", "unsaved", "stale"],
) -> bool:
    """Step 4 of :func:`_migrate_auto_discover_once`, with its return value."""
    if outcome == "stale":
        return False
    config.indexing.memory_dirs.extend(migration.new_dirs)
    config.indexing.auto_discover = False
    if outcome == "saved":
        config._migration_mtime_ns = migration.saved_mtime_ns
        import logging

        logging.getLogger(__name__).info(
            "Migrated auto_discover -> explicit memory_dirs: added %d provider path(s), left out "
            "%d that read_only_memory_dirs protects. "
            "See %s (auto_discover is deprecated and will be removed).",
            len(migration.new_dirs),
            migration.protected_count,
            migration.snapshot.path,
        )
    return True


def _persist_auto_discover_migration(
    migration: _AutoDiscoverMigration, config: Mem2MemConfig
) -> Literal["saved", "unsaved", "stale"]:
    """Write the migration result to ``config.json`` atomically.

    Waits for the lock and writes, so an event loop runs it in a thread. *config*
    is only read.

    ``stale``: the file is no longer the snapshot the migration was
    computed from, or a held lock or a failed read kept that from being checked.
    The holder may have saved an edit already. The whole file is compared, because the
    ``embedding`` section decides which ``config.d`` values are accepted.
    ``unsaved``: the file is unchanged, but it cannot be used or the write
    failed. Both are logged and left for the next load to retry.

    Persists the *complete* post-migration ``memory_dirs`` list (factory
    default included) and sets ``indexing.auto_discover`` to False so the
    one-shot migration becomes idempotent. Read-merge-write so non-migrated
    sections survive untouched.
    """
    import logging

    _log = logging.getLogger(__name__)
    snapshot = migration.snapshot
    config_path = snapshot.path

    # This runs on every legacy-config load at startup, so use a short lock
    # budget: a deferred migration (re-attempted next load) is far cheaper than
    # a 30s stall on every ``mm`` command when another writer holds the lock.
    try:
        with _config_write_lock(config_path, timeout=_MIGRATION_LOCK_BUDGET_S):
            current = _read_config_under_lock(config_path)
            if current.error is not None:
                _log.warning(
                    "Skipped the auto_discover migration: %s %s",
                    config_path,
                    current.unusable_reason(),
                )
                return "stale"
            if not current.exists or current.data != snapshot.data:
                _log.warning(
                    "Skipped the auto_discover migration: %s changed while it was running; "
                    "a later config load retries",
                    config_path,
                )
                return "stale"
            try:
                existing = _read_config_for_save(config_path, config, snapshot=current)
            except UnusableConfigFileError as exc:
                _log.warning("Skipped saving the auto_discover migration: %s", exc)
                return "unsaved"

            indexing = existing.setdefault("indexing", {})
            indexing["memory_dirs"] = [
                str(d) for d in (*config.indexing.memory_dirs, *migration.new_dirs)
            ]
            indexing["auto_discover"] = False

            _relativize_config_paths_in_place(existing)
            try:
                migration.saved_mtime_ns = _atomic_write_json(config_path, existing)
            except UnusableConfigFileError as exc:
                _log.warning("Skipped saving the auto_discover migration: %s", exc)
                return "unsaved"
            except OSError as exc:
                _log.warning(
                    "Failed to persist auto_discover migration to %s: %s", config_path, exc
                )
                return "unsaved"
    except TimeoutError:
        _log.warning(
            "auto_discover migration could not lock %s (another writer holds it); "
            "skipping this run, will retry next config load",
            config_path,
        )
        return "stale"
    return "saved"


# Fields that ``save_config_overrides`` persists but ``MUTABLE_FIELDS`` does
# not expose to generic mutation paths (``mm config set``,
# ``PATCH /api/config``). Managed by dedicated endpoints (e.g.
# ``/memory-dirs/add|remove`` for ``memory_dirs``) because their updates
# carry validation, indexing triggers, or filesystem side-effects that
# generic mutation would bypass.
#
# Pre-Z history: this set was named ``_EXTRA_PERSIST_FIELDS`` and had
# "always-persist" semantics to protect env-dependent factory defaults
# from being dropped on save (see
# ``feedback_env_dependent_factory_equality.md``). Z (delta-vs-comparand
# via ``build_comparand``) removed that need because the comparand itself
# incorporates factory output. The set was renamed to reflect its remaining
# role — marking the mutation/save asymmetry — rather than deleted.
_EXTRA_MUTATION_FIELDS: dict[str, set[str]] = {
    "indexing": {"memory_dirs"},
}


def _portable_path_str(p: Path | str | os.PathLike[str]) -> str:
    """Serialize a path as ``~/...`` if under ``$HOME``, else absolute.

    Keeps ``config.json`` portable across machines with different
    ``$HOME`` values: a config written on one machine and copied (or
    git-synced) to another resolves correctly because loaders already
    call ``Path.expanduser()`` per-field. Outside-``$HOME`` paths
    (``/var/log/...``, ``/opt/...``) stay absolute since their meaning
    is genuinely machine-specific.

    Idempotent: already-tilde input is returned verbatim. Relative
    inputs are also passed through unchanged. ``$HOME`` lookup
    failures (rare; bare-bones containers without ``HOME``) fall
    through to the absolute form.

    The ``$HOME`` prefix must match case-sensitively. ``relative_to`` folds
    case on Windows, but a directory whose parent has per-directory case
    sensitivity can have a case-only sibling of ``$HOME`` that is a different
    directory, and ``~/...`` would expand to ``$HOME``'s own on reload (#4145).
    The drive (``C:`` or ``\\\\server\\share``) is still compared without
    case, since drive letters and share names are case-insensitive.
    """
    p_str = os.fspath(p)
    if p_str.startswith("~"):
        return p_str
    p_path = Path(p_str)
    if not p_path.is_absolute():
        return p_str
    try:
        home = Path.home()
    except (RuntimeError, KeyError):
        return p_str
    try:
        rel = p_path.relative_to(home)
    except ValueError:
        return p_str
    if (
        p_path.drive.casefold() != home.drive.casefold()
        or p_path.parts[1 : len(home.parts)] != home.parts[1:]
    ):
        return p_str
    rel_str = rel.as_posix()
    if rel_str in ("", "."):
        return "~"
    return f"~/{rel_str}"


# Schema-aware: which config fields hold path values that benefit from
# home-relative serialization. Update both tuples when adding new path-
# typed fields. Loaders apply ``Path.expanduser()`` per-field, so the
# round-trip ``write tilde -> read absolute`` is symmetric.
_CONFIG_PATH_SCALAR_FIELDS: tuple[tuple[str, str], ...] = (
    ("storage", "sqlite_path"),
    ("session_trace", "jsonl_path"),
)
_CONFIG_PATH_LIST_FIELDS: tuple[tuple[str, str], ...] = (
    ("indexing", "memory_dirs"),
    ("indexing", "project_memory_dirs"),
)


def _relativize_config_paths_in_place(data: dict) -> None:
    """Rewrite known path-typed config fields as ``~/...`` if under HOME.

    Mutates *data* in place. Idempotent — safe to call on already-tilde
    values or on dicts where the target sections are missing. Accepts
    both ``str`` and ``Path`` values for path fields, so it covers the
    init-wizard write path (string-typed ``state["db_path"]``) and the
    ``save_config_overrides`` flow (Pydantic ``Path`` instances pulled
    via ``getattr``) with one transform.
    """
    for section, field in _CONFIG_PATH_SCALAR_FIELDS:
        sec = data.get(section)
        if not isinstance(sec, dict):
            continue
        val = sec.get(field)
        if isinstance(val, (str, Path)):
            sec[field] = _portable_path_str(val)
    for section, field in _CONFIG_PATH_LIST_FIELDS:
        sec = data.get(section)
        if not isinstance(sec, dict):
            continue
        val = sec.get(field)
        if isinstance(val, list):
            sec[field] = [_portable_path_str(p) if isinstance(p, (str, Path)) else p for p in val]


def _json_default(obj: object) -> object:
    """``json.dumps`` fallback for values not natively JSON-serializable.

    ``BaseModel`` entries in fields like ``namespace.rules`` must be
    written as dicts (via ``model_dump(mode="json")``) so the load path
    can re-validate them on startup. ``Path`` goes through
    ``_portable_path_str`` so home-rooted paths land as ``~/...``
    even if a future field bypasses ``_relativize_config_paths_in_place``;
    unknown types fall back to ``str()`` to preserve the original
    default=str behaviour.
    """
    if isinstance(obj, BaseModel):
        return obj.model_dump(mode="json")
    if isinstance(obj, Path):
        return _portable_path_str(obj)
    if isinstance(obj, (set, frozenset)):
        # A list the loader reads back; str() would save the repr
        # (``indexing.supported_extensions`` is a frozenset).
        return sorted(obj, key=str)
    return str(obj)


# Cross-process lock budget for config.json read-modify-write (issue #1567).
# Matches the 30s convention of _MCP/_SETTINGS/_SKILLS_LOCK_BUDGET_S in
# memtomem.context. Migration uses a shorter budget because it runs on every
# legacy-config load at startup (see _MIGRATION_LOCK_BUDGET_S below).
_CONFIG_LOCK_BUDGET_S = 30.0
_MIGRATION_LOCK_BUDGET_S = 5.0


@contextmanager
def _config_write_lock(config_path: Path, *, timeout: float | None = None) -> Iterator[None]:
    """Serialize config.json read-modify-write across processes (issue #1567).

    ``_atomic_write_json`` prevents torn/corrupt JSON, but nothing serializes
    the read→merge→write window across processes: two concurrent writers each
    read the pre-change file, merge only their own delta, and whichever
    ``os.replace``\\s second silently discards the other's update. This holds a
    ``portalocker`` sidecar lock (``.config.json.lock``) across that whole
    span so writers serialize instead of clobbering each other.

    Locks a **sidecar**, not config.json itself — ``os.replace`` rebinds the
    data-file inode mid-write, so a lock on the data file disconnects (see
    ``_file_lock``). ``config_path`` is passed by the caller (not resolved via
    ``_override_path()`` here) so migration's explicit path and isolated-HOME
    tests lock the file they actually write. On timeout ``_file_lock`` raises
    ``TimeoutError`` having acquired nothing — callers surface a clean abort.
    """
    from memtomem.context._atomic import _file_lock, _lock_path_for

    with _file_lock(_lock_path_for(config_path), timeout=timeout or _CONFIG_LOCK_BUDGET_S):
        yield


def _holds_nonfinite(value: object) -> bool:
    if isinstance(value, float):
        return not math.isfinite(value)
    if isinstance(value, (dict, list)):
        return any(map(_holds_nonfinite, value.values() if isinstance(value, dict) else value))
    return False


def refuse_nonfinite_numbers(data: Mapping[str, object], path: Path) -> None:
    """Raise if *data*, saved to *path*, would hold infinity or NaN (#4462).

    Neither is JSON. A number too large for a float, such as ``1e400``, is valid
    JSON in the file, but it is infinity once read.

    The message goes to logs and the Web UI, so it holds no directory and no text
    from the file: a key that is not a setting can be a credential.
    """
    import json

    places: list[str] = []
    for section, fields in json.loads(json.dumps(data, default=_json_default)).items():
        if not _holds_nonfinite(fields):
            continue
        declared = Mem2MemConfig.model_fields.get(section)
        if declared is None:
            places.append("unknown sections")
        elif not isinstance(fields, dict):
            places.append(section)
        else:
            known = cast("type[BaseModel]", declared.annotation).model_fields
            places += [
                f"{section}.{field}" if field in known else f"unknown keys in {section}"
                for field, value in fields.items()
                if _holds_nonfinite(value)
            ]
    places = list(dict.fromkeys(places))
    if not places:
        return
    more = " and more" if len(places) > 3 else ""
    raise UnusableConfigFileError(
        f"{path.name} was left unchanged because it would hold infinity or NaN, which JSON "
        f"cannot, in {', '.join(places[:3])}{more}. Set a finite number there or remove it first"
    )


def _atomic_write_json(path: Path, data: dict) -> int:
    """Write JSON atomically via tempfile in the same directory + os.replace.

    Prevents partial writes from corrupting config.json when the process
    dies mid-write or disk fills up. The tempfile lives in ``path.parent``
    so ``os.replace`` is a same-filesystem rename (atomic on POSIX + Windows).

    All five config.json writers (``save_config_overrides``, ``mm config
    unset``, ``mm init``'s ``_write_config_and_summary``,
    ``_persist_auto_discover_migration`` and ``register_project_memory_dir``)
    route through this helper. Atomic replace covers crash-mid-write; concurrent
    writers are serialized by ``_config_write_lock``, which callers hold across
    their read-modify-write.

    Returns the mtime in ns of the file written. It is read before the replace,
    so it can never be that of an edit made right after it.

    Raises :class:`UnusableConfigFileError`, before it creates anything, when
    *data* holds a number that JSON cannot (#4462).
    """
    import json as _json
    import os
    import tempfile

    try:
        text = _json.dumps(data, indent=2, default=_json_default, allow_nan=False)
    except ValueError:
        refuse_nonfinite_numbers(data, path)
        raise

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".config.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
            f.write(text)
        mtime_ns = tmp_path.stat().st_mtime_ns
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return mtime_ns


def build_comparand(
    *, quiet: bool = True, embedding_context: EmbeddingConfig | None = None
) -> "Mem2MemConfig":
    """Build a fresh config reflecting everything *except* user overrides.

    Comparand = built-in defaults + ``MEMTOMEM_*`` env vars + ``config.d/``
    fragments + env-dependent factory output (``memory_dirs`` etc.). This is
    **not** "pristine code default" — it represents the value that would
    apply to a field if ``~/.memtomem/config.json`` did not pin it.

    ``embedding_context`` retains the selected model's non-mutable inputs,
    even when config.json selected it, so E5's generated defaults are the
    fallback while editable pins still come only from the lower layers. Web
    resets pass :func:`saved_embedding_identity`; saves replay the same layers
    from snapshots captured under the write lock. Without this context,
    config.json is excluded completely (also used by project memory-directory
    registration).

    Two settings consumers:

    - ``save_config_overrides`` persists only fields where the live config
      differs from this comparand — closing fragment/env/factory drag-in at
      the source (see ``project_fragment_dragin_gap.md``).
    - ``GET /api/config/defaults`` (Web UI reset-to-default button) returns
      these values so the UI can pre-fill a field with "what applies if this
      override didn't exist." After Save, ``save_config_overrides`` drops
      the matching entry so env/fragment values continue to flow through. It
      keeps the entry of a field the environment sets unless the save names
      that field.

    ``Mem2MemConfig()`` construction reads env automatically via pydantic-
    settings and runs field ``default_factory`` callables, so env + factory
    values land without extra work. ``load_config_d`` then merges fragments
    on top, respecting per-field merge strategies.

    Safe to call concurrently: only reads env/filesystem, no mutation.
    Factory functions (e.g. ``_default_memory_dirs``) must remain pure.
    """
    from memtomem.config_signature import _build_config

    return _build_config(include_overrides=False, quiet=quiet, embedding_context=embedding_context)


def saved_embedding_identity(*, quiet: bool = True) -> EmbeddingConfig:
    """Resolve the embedding identity the saved config stack will load.

    The ``embedding_context`` behind delta-only saves and Web reset-to-default,
    so ↺ offers exactly the value Save prunes. It comes from the file layers,
    never from a live config: embedding identity is not a mutable field, so a
    save never writes it and the next load uses the file's. A runtime that
    diverged from the file (``revert_to_stored``, a file edited under a
    running server) would otherwise judge pins against a profile nothing
    reloads (#2399 review). Validation is skipped: this is a comparison input,
    and the complete load still rejects an invalid profile.
    """
    from memtomem.config_signature import build_fresh_config

    return build_fresh_config(
        migrate=False, strict_overrides=False, quiet=quiet, validate_profile=False
    ).embedding


def rejected_sections(*configs: object) -> dict[str, str]:
    """``{section: reason}`` for config.json sections that failed validation.

    A section that is not an object is not listed: a save refuses the whole
    file for it.
    """
    return {
        entry.section: entry.error
        for config in configs
        for entry in getattr(config, "load_diagnostics", ())
        if entry.layer == "config.json"
        and entry.section is not None
        and entry.error != _NOT_AN_OBJECT
    }


def rejected_section_error(
    section_name: str, problem: str = "failed validation"
) -> UnusableConfigFileError:
    """The refusal to save an edit of a section whose file values are not in use.

    The default gives no validation reason: a reason can hold a path, and the
    Web UI shows this text.
    """
    return UnusableConfigFileError(
        f"{_override_path().name} was left unchanged because its [{section_name}] section "
        f"{problem}. Fix that section in the file or with `mm config set`"
    )


def save_config_overrides(
    config: Mem2MemConfig,
    mutable_fields: dict[str, set[str]] | None = None,
    *,
    changed: Iterable[str] | None = None,
    repair: bool = False,
) -> "SaveReceipt":
    """Persist user-set overrides to ~/.memtomem/config.json.

    **Delta-only write**: compare *config* to a freshly built comparand
    (defaults + env + fragments + env-dependent factories). Only fields
    that differ are written; fields that match the comparand are dropped
    from the output (and any matching existing entry is pruned).

    *changed* names the ``section.field`` values the caller edited, and only
    those are written or pruned (#4431). *config* can hold runtime values of
    other fields that nobody asked to save. The exception is ``memory_dirs``:
    an entry equal to the comparand is pruned by any save, because the
    ``auto_discover`` migration writes the default there. It stays while the
    environment sets the field, or while ``indexing`` or ``embedding`` is
    rejected.

    The edit was validated beside the values in *config*, which can differ from
    what the file, the fragments and the environment give. The merged file is
    therefore loaded once, and :class:`UnsavedDependencyError` is raised,
    with nothing written, when an edited section would not be accepted, also
    if the file was not accepted before the edit. ``embedding`` and
    ``indexing`` are checked together, because the profile sets the chunk
    budget. A fault in a section that is not edited does not refuse the save
    (#4363). The limits of a single value, such as a maximum, are not checked
    here: the caller must have applied them.

    Without *changed* every field is compared, and one that differs is written.
    An existing entry that matches is still not pruned when the environment
    sets its field (#4415), because a load skips it and *config* matches the
    comparand whatever the file holds. Nor is it pruned while a ``config.d``
    file, or its section in one, is rejected as a whole and *config* holds the
    value the file gives (#4386), because the comparand lacks what the fragment
    would set. A single skipped field does not count, and ``memory_dirs`` is
    not covered.

    A kept entry is not checked against a value the environment hides or a
    fragment that is ignored, and can conflict with it later.

    This closes three silent-persistence patterns in one mechanism:

    - default-equal fields (PR #256 drop-default) — comparand contains
      the default value for fields not set by env/fragment.
    - env-sourced values (e.g. ``MEMTOMEM_MMR__ENABLED=true`` no longer
      drag-pins into ``config.json``).
    - fragment-sourced values (e.g. ``config.d/noise.json`` contents
      don't copy into ``config.json`` when an unrelated field is saved;
      the fragment stays the source of truth).

    Uses **read-merge-write** so non-mutable keys (init-only settings like
    ``embedding.provider``, ``storage.sqlite_path``) carry across saves. Raises
    :class:`UnusableConfigFileError` and writes nothing when the existing file
    cannot be merged into (#4339).

    A section that failed validation is kept as the file has it, because
    *config* holds fallback values for it (#4363). An edit in such a section
    raises, unless *repair* is true and the file's section is valid with the
    edit applied. Only a caller that exits after the save may pass *repair*: the
    section's other values are not in *config*, so a later save from the same
    process could write the fallback values over them.

    While ``embedding`` is rejected, ``indexing`` is treated alike, except that
    an edit of it needs no *repair*.

    The saved identity and comparison baseline share file snapshots captured
    under the write lock. This serializes them with cooperating config.json
    writers; config.d and manual edits that bypass the lock are not an atomic
    multi-file transaction.

    Returns a :class:`SaveReceipt` describing what the file held before and
    after, captured **inside** the write lock. Callers that want to report on
    a specific key must use the receipt rather than re-reading the file: a
    concurrent writer between the save and a follow-up read would make the
    report describe someone else's write (issue #2108).
    """
    try:
        config.session_trace.model_validate(config.session_trace.model_dump())
    except ValidationError as e:
        raise ValueError(validation_error_message(e))

    base_fields: dict[str, set[str]] = mutable_fields or MUTABLE_FIELDS
    import json

    from memtomem.config_signature import _build_config, rebase_embedding
    from memtomem.embedding.profiles import fill_e5_defaults
    from memtomem.errors import ConfigError

    path = _override_path()

    # Hold the sidecar lock across read→merge→write so a concurrent writer
    # (e.g. the Web UI PATCH path racing a terminal ``mm config set``) can't
    # read the pre-change file and clobber our delta (issue #1567). Web callers
    # already run under an in-process asyncio lock and wrap this in their own
    # timeout; the file lock's TimeoutError surfaces there as a 503.
    with _config_write_lock(path):
        existing = _read_config_for_save(path, config)
        before = copy.deepcopy(existing)

        # Resolve both comparison inputs from this locked file generation.
        # Building them before acquiring the lock can prune an explicit value
        # against a model the file no longer selects (#2437). Reuse fragments
        # as well so the two builds cannot observe different lower layers.
        fragments = tuple(_read_config_fragments(_config_d_path()))
        saved = _build_config(
            migrate=False,
            quiet=True,
            validate_profile=False,
            _override_snapshot=_ConfigFileSnapshot(path, data=existing),
            _fragment_snapshots=fragments,
        )
        identity = saved.embedding
        # The file can have changed since *config* was loaded, in either
        # direction. Both ways *config* lacks the section's values.
        rejected = rejected_sections(config, saved)
        requested = None if changed is None else set(changed)
        merged_sections: set[str] = set()
        edited_sections: set[str] = set()
        comparand = _build_config(
            include_overrides=False,
            quiet=True,
            embedding_context=identity,
            _fragment_snapshots=fragments,
        )
        # Sections whose config.d content was ignored, so the comparand may lack
        # it. ``None`` stands for a file that could not be used at all.
        unapplied = {e.section for e in comparand.load_diagnostics}
        if "embedding" in unapplied:
            unapplied.add("indexing")  # its generated defaults follow the profile
        # Rebase a copy of the live config onto the same saved identity and
        # regenerate only unset profile values. Preserve the caller's object
        # and explicit-field tracking even when its runtime identity diverges.
        live_view = config.model_copy(deep=True)
        live_view.embedding = rebase_embedding(identity, config.embedding)
        fill_e5_defaults(live_view)
        # Directories that a deferred migration added are nobody's edit. Saved, the
        # list would hide the ignored fragment's once that is fixed (#4436).
        if (
            requested is None
            and config._deferred_memory_dirs == tuple(config.indexing.memory_dirs)
            and "memory_dirs" not in existing.get("indexing", {})
        ):
            live_view.indexing.memory_dirs = list(comparand.indexing.memory_dirs)

        # Union with dedicated-endpoint fields (memory_dirs). No exemption —
        # env-dependent factory output is already part of the comparand, so
        # "current == factory" still drops cleanly.
        sections = {*base_fields, *_EXTRA_MUTATION_FIELDS}
        for section_name in sections:
            live_section = getattr(live_view, section_name, None)
            comp_section = getattr(comparand, section_name, None)
            if live_section is None or comp_section is None:
                continue
            keys = base_fields.get(section_name, set()) | _EXTRA_MUTATION_FIELDS.get(
                section_name, set()
            )

            section_data: dict[str, object] = existing.get(section_name, {})
            if requested is not None:
                extra = _EXTRA_MUTATION_FIELDS.get(section_name, set())
                named = {key for key in keys if f"{section_name}.{key}" in requested}
                # The auto_discover migration writes the default directories. Remove
                # them when that is what the file holds now.
                leftover = {
                    key
                    for key in (keys & extra & section_data.keys()) - named
                    if section_name not in rejected
                    and not (section_name == "indexing" and "embedding" in rejected)
                    and env_var_owning(section_name, key) is None
                    and getattr(getattr(saved, section_name), key) == getattr(comp_section, key)
                }
                for key in leftover:
                    del section_data[key]
                if not named:
                    if leftover and not section_data:
                        del existing[section_name]
                    continue
                keys = named
                edited_sections.add(section_name)

            # Generated indexing defaults follow the embedding profile. While
            # that is not in use they cannot show that a value is redundant.
            if section_name in rejected or (section_name == "indexing" and "embedding" in rejected):
                # Without *changed*, an edit shows only as a difference: from the
                # fallback, or for a valid section from what the file gives.
                unedited = (
                    comp_section if section_name in rejected else getattr(saved, section_name)
                )
                if requested is None:
                    keys = {
                        key
                        for key in keys
                        if getattr(live_section, key, None) != getattr(unedited, key, None)
                    }
                if not keys:
                    continue
                if section_name in rejected and (not repair or requested is None):
                    raise rejected_section_error(section_name)
                merged_sections.add(section_name)

            for key in keys:
                live_val = getattr(live_section, key, None)
                comp_val = getattr(comp_section, key, None)
                if live_val is None or live_val == comp_val:
                    # A load skips the file's value for a field the environment
                    # sets, so this match does not make that value redundant.
                    if requested is None and env_var_owning(section_name, key) is not None:
                        continue
                    # The same holds for a saved ``rerank.top_k`` behind a variable of
                    # that name. It does not hide a saved ``min_pool``, so a value the
                    # load does not give is an edit (#4452).
                    if (
                        requested is None
                        and (section_name, key) == ("rerank", "min_pool")
                        and env_var_owning("rerank", "top_k") is not None
                        and live_val == saved.rerank.min_pool
                    ):
                        continue
                    # Nor does it while config.d content for the section is ignored.
                    # A live value the file does not give is an edit, not a kept entry.
                    if (
                        requested is None
                        and not unapplied.isdisjoint({None, section_name})
                        and key not in _EXTRA_MUTATION_FIELDS.get(section_name, set())
                        and live_val == getattr(getattr(saved, section_name), key, None)
                    ):
                        continue
                    section_data.pop(key, None)
                else:
                    section_data[key] = live_val
                # ``rerank.top_k`` migrates to ``min_pool`` when ``min_pool`` is
                # absent on load, so pruning or saving ``min_pool`` must also
                # retire the deprecated alias (#4452).
                if section_name == "rerank" and key == "min_pool":
                    section_data.pop("top_k", None)

            if section_data:
                existing[section_name] = section_data
            else:
                existing.pop(section_name, None)

        # A kept section stays as the user wrote it, path spelling included.
        _relativize_config_paths_in_place(
            {name: value for name, value in existing.items() if name not in rejected}
        )

        # The edit was valid beside the live values; the file's can conflict with it.
        # Checked as the JSON a load will read.
        checked = merged_sections | edited_sections
        if checked:
            found: dict[str | None, str]
            try:
                merged = _build_config(
                    migrate=False,
                    quiet=True,
                    validate_profile=not checked.isdisjoint({"embedding", "indexing"}),
                    _override_snapshot=_ConfigFileSnapshot(
                        path,
                        data=json.loads(json.dumps(existing, default=_json_default)),
                        proposed=True,
                    ),
                    _fragment_snapshots=fragments,
                )
            except ValidationError as exc:
                found = {None: validation_error_message(exc)}
            except (ConfigError, ValueError) as exc:
                found = {None: str(exc)}
            else:
                found = {k: v for k, v in rejected_sections(merged).items() if k in checked}
            for section, invalid in found.items():
                reason = f": {invalid}" if repair else ""
                if merged_sections and (section is None or section in merged_sections):
                    raise rejected_section_error(
                        section or max(merged_sections), f"is not valid with this change{reason}"
                    )
                raise UnsavedDependencyError(
                    f"The edit was not saved because a restart would not accept {path.name} "
                    f"with it{reason}. `mm config show` lists the values that are set now"
                )

        _atomic_write_json(path, existing)
        return SaveReceipt(before=before, after=copy.deepcopy(existing))


def canonical_project_tier_dir(target_dir: Path) -> Path:
    """*target_dir* resolved, or ``ValueError`` when it cannot be registered as a tier."""
    resolved = target_dir.expanduser().resolve()
    # Must be ``<project_root>/.memtomem/memories[.local]`` with a NON-EMPTY
    # project root above ``.memtomem`` — the scope classifier only matches
    # ``/.memtomem/...`` at a positive offset (something before the marker),
    # so a root-level ``/.memtomem/memories`` would register but never
    # classify as a project tier. ``project_root == project_root.parent`` is
    # true only at the filesystem root.
    memtomem_dir = resolved.parent
    project_root = memtomem_dir.parent
    if (
        resolved.name not in ("memories", "memories.local")
        or memtomem_dir.name != ".memtomem"
        or not project_root.name
        or project_root == project_root.parent
    ):
        raise ValueError(
            f"not a project memory tier directory: {resolved} "
            "(expected <project>/.memtomem/memories or <project>/.memtomem/memories.local)"
        )
    return resolved


def _read_registration_config(path: Path) -> dict[str, Any]:
    """config.json as a dict whose ``indexing`` entry is a dict.

    A missing file reads as ``{"indexing": {}}``.
    """
    import json as _json

    existing: Any = {}
    if path.exists():
        existing = _json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(existing, dict):
        raise ValueError(f"config file is not a JSON object: {path}")
    if not isinstance(existing.get("indexing"), dict):
        existing["indexing"] = {}
    return existing


def _registration_list(existing: dict[str, Any], path: Path) -> list[object]:
    """The list registration appends to.

    Mirrors load semantics: config.json REPLACES the fragment-appended value
    when it holds a list. A non-null, non-list value is rejected rather than
    treated as absent so registration never overwrites a user's mistake.
    """
    raw = existing["indexing"].get("project_memory_dirs")
    if isinstance(raw, list):
        return list(raw)
    if raw is not None:
        raise ValueError(
            f"indexing.project_memory_dirs in {path} must be a list, got {type(raw).__name__}"
        )
    # A fragment may be valid only under the target file's profile. A
    # context-free comparand would discard its entire indexing section and
    # let the registrar's REPLACE-on-load write hide existing roots. Replay
    # the exact data read, with no migration or final runtime validation:
    # registration can repair an otherwise incomplete config and must not
    # consult a different config.json.
    from memtomem.config_signature import _build_config

    loaded = _build_config(
        quiet=True,
        validate_profile=False,
        _override_snapshot=_ConfigFileSnapshot(path, data=existing),
    )
    return list(loaded.indexing.project_memory_dirs)


def _resolved_dirs(dirs: Iterable[object]) -> set[str]:
    """Resolve directory entries to case-preserving strings.

    Keyed by ``str`` rather than ``Path`` because ``WindowsPath`` equality and
    hashing fold case even on directories with per-directory case sensitivity
    enabled (#4091).
    """
    return {
        str(Path(str(d)).expanduser().resolve()) for d in dirs if isinstance(d, (str, pathlib.Path))
    }


@dataclass(frozen=True)
class ProjectDirRegistration:
    """What :func:`register_project_memory_dir` would find and write."""

    registered: bool
    new_roots: tuple[Path, ...]
    """Roots a registration would write that config.json does not hold yet, the target first."""


def inspect_project_memory_dir(
    target_dir: Path, config_path: Path | None = None
) -> ProjectDirRegistration:
    """What a registration of *target_dir* would do, from one read of config.json.

    Without a saved list a registration writes the whole list in use, so every
    entry of that list is a new root, not only the tier.

    Takes no lock, since writers publish config.json with an atomic replace,
    so the answer can be stale by the time a registration runs. It is not
    whether the running configuration holds the tier: an environment variable
    replaces a saved list. Raises what the registration read raises.
    """
    resolved = canonical_project_tier_dir(target_dir)
    path = config_path if config_path is not None else _override_path()
    existing = _read_registration_config(path)
    entries = _registration_list(existing, path)
    if str(resolved) in _resolved_dirs(entries):
        return ProjectDirRegistration(registered=True, new_roots=())
    if isinstance(existing["indexing"].get("project_memory_dirs"), list):
        return ProjectDirRegistration(registered=False, new_roots=(resolved,))
    in_use = (Path(str(entry)) for entry in entries)
    return ProjectDirRegistration(registered=False, new_roots=(resolved, *in_use))


def project_memory_dir_registered(target_dir: Path, config_path: Path | None = None) -> bool:
    """Whether :func:`register_project_memory_dir` would leave the config as it is.

    Reads as :func:`inspect_project_memory_dir` does.
    """
    return inspect_project_memory_dir(target_dir, config_path).registered


def register_project_memory_dir(target_dir: Path, config_path: Path | None = None) -> bool:
    """Append *target_dir* to ``indexing.project_memory_dirs`` in config.json.

    The dedicated registration write for ``mm mem init`` (ADR-0011 project
    tier opt-in). The whole read→append→write sequence runs inside
    ``_config_write_lock`` so two concurrent registrations cannot each read
    the pre-change file and clobber the other's entry.

    ``project_memory_dirs`` is deliberately **not** in
    ``_EXTRA_MUTATION_FIELDS``: ``save_config_overrides`` compares the live
    (possibly stale — a long-running ``mm web`` loaded config at startup)
    value against the comparand, and membership would let an unrelated
    settings save silently drop a registration made after that process
    started. Keeping the field out of every generic save path means those
    writers never touch the key; this helper and manual editing are the only
    writers.

    Because ``config.json`` is a REPLACE-on-load layer (unlike ``config.d``
    fragments, which APPEND), the helper persists the full merged list —
    fragment-contributed entries included — not just the new entry;
    otherwise the write would mask fragment registrations on the next load.

    Returns ``True`` when newly registered, ``False`` when *target_dir* is
    already registered (config.json or a fragment). Raises ``ValueError``
    when *target_dir* is not a canonical ``.memtomem/memories[.local]``
    tier directory, ``TimeoutError`` when another writer holds the config
    lock, and ``OSError`` when the write itself fails.
    """
    resolved = canonical_project_tier_dir(target_dir)
    path = config_path if config_path is not None else _override_path()

    with _config_write_lock(path):
        existing = _read_registration_config(path)
        indexing = existing["indexing"]
        effective = _registration_list(existing, path)
        registered = _resolved_dirs(effective)
        if str(resolved) in registered:
            return False

        effective.append(resolved)
        indexing["project_memory_dirs"] = effective

        _relativize_config_paths_in_place(existing)
        _atomic_write_json(path, existing)
        return True
