"""Versioned, non-secret retrieval-profile documents (#1844).

A *retrieval profile* is a portable JSON document naming a set of
ranking-affecting configuration knobs — enough to explain or reproduce a replay
report's ``fingerprints.profile`` hash without ever carrying a secret, an
absolute path, or a value tied to one machine. Profiles let a reviewer describe
"BM25-only with 14-day decay" once and replay it against an evaluation case set
on any install (see :mod:`memtomem.quality.experiment`).

Design invariants (mirrored from :mod:`memtomem.quality.fingerprints` and the
project's privacy contract):

1. **Only index-compatible, non-secret sections are profile-eligible.** Embedding
   identity, the FTS tokenizer, storage/index paths, and LLM credentials are
   *pinned* to the ambient config — the shared corpus/index snapshot was built
   with them, so a document that changed them could not search the same vectors.
   They are rejected with a targeted error, never silently applied.
2. **Secrets/paths cannot persist or echo.** Secret-shaped field *names* are
   rejected at any depth (:func:`~memtomem.secret_masking.is_secret_key`); the
   only free-string values that survive into the canonical form (``name``,
   ``description``, ``rerank.model``) are secret-scanned and path-shape rejected.
   Validation errors are built from field locations + controlled messages and
   never chain the offending input.
3. **Equivalent definitions share one fingerprint.** Canonicalization resolves
   every omitted eligible knob to its package default and normalizes floats, so
   an omitted field and its explicitly-written default hash identically. The
   same defaults-resolved values are what :func:`apply_profile` executes, so a
   document cannot hash as one profile and run as another.
"""

from __future__ import annotations

import math
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError, field_validator, model_validator

from memtomem.config import (
    AccessConfig,
    ContextWindowConfig,
    DecayConfig,
    EntityBoostConfig,
    ImportanceConfig,
    Mem2MemConfig,
    MMRConfig,
    QueryExpansionConfig,
    RerankConfig,
    SearchConfig,
    SessionSummaryConfig,
)
from memtomem.embedding.aliases import FASTEMBED_RERANKER_SIZES
from memtomem.errors import EvalCaseValidationError
from memtomem.privacy import scan
from memtomem.quality.fingerprints import _sha256_json
from memtomem.secret_masking import is_secret_key

__all__ = [
    "PROFILE_SCHEMA_VERSION",
    "SUPPORTED_PROFILE_SCHEMA_VERSIONS",
    "PROFILE_KIND",
    "RetrievalProfileDoc",
    "load_profile_document",
    "canonicalize_profile",
    "profile_doc_fingerprint",
    "apply_profile",
    "profile_warnings",
]

PROFILE_SCHEMA_VERSION = 4
PROFILE_KIND = "retrieval_profile"

# Versions this build can load. New documents are written at
# ``PROFILE_SCHEMA_VERSION``; older ones keep their own canonical shape so an
# existing profile's identity does not move when a new ranking stage adds a
# section (see ``_SECTIONS_BY_VERSION``).
SUPPORTED_PROFILE_SCHEMA_VERSIONS: tuple[int, ...] = (1, 2, 3, 4)

# Sections eligible per schema version. A version only ever *gains* sections:
# v2 added ``entity_boost`` with the Stage-7b entity-match boost. Canonicalizing
# a v1 document against the v1 set keeps its fingerprint byte-identical to what
# this repo produced before that stage existed, so upgrading the package does
# not read as profile drift.
_SECTIONS_BY_VERSION: dict[int, frozenset[str]] = {
    1: frozenset(
        {
            "search",
            "decay",
            "mmr",
            "access",
            "importance",
            "context_window",
            "rerank",
            "query_expansion",
            "session_summary",
        }
    ),
    2: frozenset(
        {
            "search",
            "decay",
            "mmr",
            "access",
            "importance",
            "entity_boost",
            "context_window",
            "rerank",
            "query_expansion",
            "session_summary",
        }
    ),
    # v3 adds no section — it adds the ``rerank.timeout_s`` field (see
    # ``_FIELD_OVERRIDES_BY_VERSION``).
    3: frozenset(
        {
            "search",
            "decay",
            "mmr",
            "access",
            "importance",
            "entity_boost",
            "context_window",
            "rerank",
            "query_expansion",
            "session_summary",
        }
    ),
    # v4 adds no section — it adds ``decay.exempt_code_chunks`` and
    # ``entity_boost.{symbol_boost_enabled,symbol_max_boost}`` (see
    # ``_FIELD_OVERRIDES_BY_VERSION``).
    4: frozenset(
        {
            "search",
            "decay",
            "mmr",
            "access",
            "importance",
            "entity_boost",
            "context_window",
            "rerank",
            "query_expansion",
            "session_summary",
        }
    ),
}

# Each eligible section maps to the config section class used to resolve
# omitted knobs to package defaults (and to run that section's own validators).
# The order here is the canonical section order in the fingerprint payload.
_SECTION_CLASSES: dict[str, type[BaseModel]] = {
    "search": SearchConfig,
    "decay": DecayConfig,
    "mmr": MMRConfig,
    "access": AccessConfig,
    "importance": ImportanceConfig,
    "entity_boost": EntityBoostConfig,
    "context_window": ContextWindowConfig,
    "rerank": RerankConfig,
    "query_expansion": QueryExpansionConfig,
    "session_summary": SessionSummaryConfig,
}

# The eligible fields per section — the ranking-affecting, non-secret,
# index-independent subset. Mirrors the profile_fingerprint allowlist. Every
# other field of these sections (tokenizer, cache_ttl, api_key, the summary
# generation knobs, …) is pinned to the ambient config and folded back in
# :func:`apply_profile`.
_ELIGIBLE_FIELDS: dict[str, tuple[str, ...]] = {
    "search": (
        "default_top_k",
        "bm25_candidates",
        "dense_candidates",
        "rrf_k",
        "enable_bm25",
        "enable_dense",
        "rrf_weights",
    ),
    "decay": ("enabled", "half_life_days", "exempt_code_chunks"),
    "mmr": ("enabled", "lambda_param"),
    "access": ("enabled", "max_boost"),
    "importance": ("enabled", "max_boost", "weights"),
    "entity_boost": (
        "enabled",
        "max_boost",
        "query_entity_types",
        "min_confidence",
        "symbol_boost_enabled",
        "symbol_max_boost",
    ),
    "context_window": ("enabled", "window_size"),
    "rerank": ("enabled", "provider", "model", "oversample", "min_pool", "max_pool", "timeout_s"),
    "query_expansion": ("enabled", "max_terms", "strategy"),
    "session_summary": (
        "expansion_lookup_top_k",
        "expansion_score_threshold",
        "expansion_rescue_weight",
    ),
}

# Per-version field-set overrides. ``_ELIGIBLE_FIELDS`` above is the CURRENT
# (v4) shape; a version's canonical payload must never change after release
# (the same contract ``_SECTIONS_BY_VERSION`` keeps for sections), so an older
# version pins the field tuple it shipped with. v3 added ``rerank.timeout_s``;
# v4 added ``decay.exempt_code_chunks`` and
# ``entity_boost.{symbol_boost_enabled,symbol_max_boost}``.
_FIELD_OVERRIDES_BY_VERSION: dict[int, dict[str, tuple[str, ...]]] = {
    1: {
        "decay": ("enabled", "half_life_days"),
        "rerank": ("enabled", "provider", "model", "oversample", "min_pool", "max_pool"),
    },
    2: {
        "decay": ("enabled", "half_life_days"),
        "entity_boost": ("enabled", "max_boost", "query_entity_types", "min_confidence"),
        "rerank": ("enabled", "provider", "model", "oversample", "min_pool", "max_pool"),
    },
    3: {
        "decay": ("enabled", "half_life_days"),
        "entity_boost": ("enabled", "max_boost", "query_entity_types", "min_confidence"),
    },
}


def _eligible_fields(schema_version: int, section: str) -> tuple[str, ...]:
    """The eligible fields of ``section`` as of ``schema_version``."""
    override = _FIELD_OVERRIDES_BY_VERSION.get(schema_version, {})
    return override.get(section, _ELIGIBLE_FIELDS[section])


# Config sections that are pinned to the ambient install wholesale. Named here
# only to give a document author a targeted error instead of a generic
# "extra inputs are not permitted". Not exhaustive — the ``extra="forbid"`` on
# ``ProfileKnobs`` is the backstop for anything not listed.
_PINNED_SECTIONS: frozenset[str] = frozenset(
    {"embedding", "llm", "storage", "indexing", "namespace", "webhook", "session_trace"}
)

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_DESCRIPTION_MAX_LEN = 500
_MODEL_MAX_LEN = 200
# A reranker model id is one or two plain segments joined by a single slash
# (e.g. ``Xenova/ms-marco-MiniLM-L-6-v2``). No leading dot, no drive letter, no
# ``..``, no backslash — those are path shapes, not model ids.
_MODEL_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


# --------------------------------------------------------------------------- #
# Scalar guards (mode="before"): run only for explicitly-present fields, before
# strict coercion. They reject the traps strict mode misses (bool-for-int,
# NaN/Inf, oversized ints) and normalize int→float for float knobs so a JSON
# author can write ``14`` for a float field. An explicit ``null`` is rejected
# (real config fields are non-nullable — null-as-omission would fail later, in
# the wrong layer); omit the field to take the default.
# --------------------------------------------------------------------------- #
def _reject_null(v: Any, name: str) -> None:
    if v is None:
        raise ValueError(f"{name}: null is not allowed; omit the field to use its default")


def _guard_int(v: Any, name: str) -> int:
    _reject_null(v, name)
    if isinstance(v, bool) or not isinstance(v, int):
        raise ValueError(f"{name} must be an integer")
    return v


def _guard_bool(v: Any, name: str) -> bool:
    _reject_null(v, name)
    if not isinstance(v, bool):
        raise ValueError(f"{name} must be a boolean")
    return v


def _guard_float(v: Any, name: str) -> float:
    _reject_null(v, name)
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ValueError(f"{name} must be a number")
    try:
        fv = float(v)
    except (OverflowError, ValueError):  # oversized int
        raise ValueError(f"{name} is out of range") from None
    if not math.isfinite(fv):
        raise ValueError(f"{name} must be a finite number")
    return fv


def _guard_float_list(v: Any, name: str, *, length: int) -> list[float]:
    _reject_null(v, name)
    if not isinstance(v, list):
        raise ValueError(f"{name} must be a list of {length} numbers")
    if len(v) != length:
        raise ValueError(f"{name} must have exactly {length} elements")
    out = [_guard_float(x, f"{name}[]") for x in v]
    if any(x < 0 for x in out):
        raise ValueError(f"{name} entries must be >= 0")
    return out


def _guard_str_list(v: Any, name: str) -> list[str]:
    _reject_null(v, name)
    if not isinstance(v, list):
        raise ValueError(f"{name} must be a list of strings")
    if not v:
        raise ValueError(f"{name} must not be empty")
    for x in v:
        _reject_null(x, f"{name}[]")
        if not isinstance(x, str):
            raise ValueError(f"{name} entries must be strings")
    return list(v)


# --------------------------------------------------------------------------- #
# Per-section knob models. All strict + extra="forbid": unknown/pinned fields
# are rejected here (the before-validators above supply the type discipline
# strict mode does not, and normalize int→float for float knobs).
# --------------------------------------------------------------------------- #
class _Knobs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class SearchKnobs(_Knobs):
    default_top_k: int | None = None
    bm25_candidates: int | None = None
    dense_candidates: int | None = None
    rrf_k: int | None = None
    enable_bm25: bool | None = None
    enable_dense: bool | None = None
    rrf_weights: list[float] | None = None

    @field_validator("default_top_k", "bm25_candidates", "dense_candidates", "rrf_k", mode="before")
    @classmethod
    def _ints(cls, v: Any, info: Any) -> Any:
        return _guard_int(v, info.field_name)

    @field_validator("enable_bm25", "enable_dense", mode="before")
    @classmethod
    def _bools(cls, v: Any, info: Any) -> Any:
        return _guard_bool(v, info.field_name)

    @field_validator("rrf_weights", mode="before")
    @classmethod
    def _weights(cls, v: Any) -> Any:
        guarded = _guard_float_list(v, "rrf_weights", length=2)
        # Parity with config/request validation (#2092/#2094): an all-zero
        # pair disables every leg and is meaningless as a profile knob.
        if not any(guarded):
            raise ValueError("rrf_weights entries cannot both be zero")
        return guarded


class DecayKnobs(_Knobs):
    enabled: bool | None = None
    half_life_days: float | None = None
    # Requires schema_version >= 4 — enforced in the document validator.
    exempt_code_chunks: bool | None = None

    @field_validator("enabled", "exempt_code_chunks", mode="before")
    @classmethod
    def _bool(cls, v: Any, info: Any) -> Any:
        return _guard_bool(v, info.field_name)

    @field_validator("half_life_days", mode="before")
    @classmethod
    def _float(cls, v: Any, info: Any) -> Any:
        return _guard_float(v, info.field_name)


class MMRKnobs(_Knobs):
    enabled: bool | None = None
    lambda_param: float | None = None

    @field_validator("enabled", mode="before")
    @classmethod
    def _bool(cls, v: Any, info: Any) -> Any:
        return _guard_bool(v, info.field_name)

    @field_validator("lambda_param", mode="before")
    @classmethod
    def _float(cls, v: Any, info: Any) -> Any:
        return _guard_float(v, info.field_name)


class AccessKnobs(_Knobs):
    enabled: bool | None = None
    max_boost: float | None = None

    @field_validator("enabled", mode="before")
    @classmethod
    def _bool(cls, v: Any, info: Any) -> Any:
        return _guard_bool(v, info.field_name)

    @field_validator("max_boost", mode="before")
    @classmethod
    def _float(cls, v: Any, info: Any) -> Any:
        return _guard_float(v, info.field_name)


class ImportanceKnobs(_Knobs):
    enabled: bool | None = None
    max_boost: float | None = None
    weights: list[float] | None = None

    @field_validator("enabled", mode="before")
    @classmethod
    def _bool(cls, v: Any, info: Any) -> Any:
        return _guard_bool(v, info.field_name)

    @field_validator("max_boost", mode="before")
    @classmethod
    def _float(cls, v: Any, info: Any) -> Any:
        return _guard_float(v, info.field_name)

    @field_validator("weights", mode="before")
    @classmethod
    def _weights(cls, v: Any) -> Any:
        # Four recency/access/importance/length weights (see ImportanceConfig).
        return _guard_float_list(v, "weights", length=4)


class EntityBoostKnobs(_Knobs):
    enabled: bool | None = None
    max_boost: float | None = None
    query_entity_types: list[str] | None = None
    min_confidence: float | None = None
    # Requires schema_version >= 4 — enforced in the document validator.
    symbol_boost_enabled: bool | None = None
    symbol_max_boost: float | None = None

    @field_validator("enabled", "symbol_boost_enabled", mode="before")
    @classmethod
    def _bool(cls, v: Any, info: Any) -> Any:
        return _guard_bool(v, info.field_name)

    @field_validator("max_boost", "min_confidence", "symbol_max_boost", mode="before")
    @classmethod
    def _float(cls, v: Any, info: Any) -> Any:
        return _guard_float(v, info.field_name)

    @field_validator("query_entity_types", mode="before")
    @classmethod
    def _types(cls, v: Any) -> Any:
        # Membership in the valid-type vocabulary is EntityBoostConfig's
        # validator; this guard only enforces shape.
        return _guard_str_list(v, "query_entity_types")


class ContextWindowKnobs(_Knobs):
    enabled: bool | None = None
    window_size: int | None = None

    @field_validator("enabled", mode="before")
    @classmethod
    def _bool(cls, v: Any, info: Any) -> Any:
        return _guard_bool(v, info.field_name)

    @field_validator("window_size", mode="before")
    @classmethod
    def _int(cls, v: Any, info: Any) -> Any:
        return _guard_int(v, info.field_name)


class RerankKnobs(_Knobs):
    enabled: bool | None = None
    provider: str | None = None  # closed vocabulary via _provider below
    model: str | None = None
    oversample: float | None = None
    min_pool: int | None = None
    max_pool: int | None = None
    # Requires schema_version >= 3 — enforced in the document validator, not
    # here: the knob model is version-agnostic by design.
    timeout_s: float | None = None

    @field_validator("enabled", mode="before")
    @classmethod
    def _bool(cls, v: Any, info: Any) -> Any:
        return _guard_bool(v, info.field_name)

    @field_validator("oversample", "timeout_s", mode="before")
    @classmethod
    def _float(cls, v: Any, info: Any) -> Any:
        return _guard_float(v, info.field_name)

    @field_validator("min_pool", "max_pool", mode="before")
    @classmethod
    def _ints(cls, v: Any, info: Any) -> Any:
        return _guard_int(v, info.field_name)

    @field_validator("provider", mode="before")
    @classmethod
    def _provider(cls, v: Any) -> Any:
        _reject_null(v, "provider")
        # Closed vocabulary — the underlying config field is an open string, so
        # the document layer is where the allowlist lives.
        if v not in ("fastembed", "local", "cohere"):
            raise ValueError("provider must be 'fastembed', 'local', or 'cohere'")
        return v

    @field_validator("model", mode="before")
    @classmethod
    def _model(cls, v: Any) -> Any:
        _reject_null(v, "model")
        if not isinstance(v, str):
            raise ValueError("model must be a string")
        if not v or len(v) > _MODEL_MAX_LEN:
            raise ValueError(f"model must be 1-{_MODEL_MAX_LEN} characters")
        if scan(v):
            # Secret-shaped model id — reject without echoing the value.
            raise ValueError("model must not contain a secret-shaped value")
        # A model id is one or two plain segments joined by a single slash. Any
        # other slash/backslash/drive/dot shape is a path, not a model id.
        segments = v.split("/")
        if len(segments) > 2 or not all(_MODEL_SEGMENT_RE.fullmatch(s) for s in segments):
            raise ValueError("model must be a plain model id (no path-shaped value)")
        return v


class QueryExpansionKnobs(_Knobs):
    enabled: bool | None = None
    max_terms: int | None = None
    strategy: str | None = None

    @field_validator("enabled", mode="before")
    @classmethod
    def _bool(cls, v: Any, info: Any) -> Any:
        return _guard_bool(v, info.field_name)

    @field_validator("max_terms", mode="before")
    @classmethod
    def _max_terms(cls, v: Any) -> Any:
        iv = _guard_int(v, "max_terms")
        if iv < 1:
            raise ValueError("max_terms must be >= 1")
        return iv

    @field_validator("strategy", mode="before")
    @classmethod
    def _strategy(cls, v: Any) -> Any:
        _reject_null(v, "strategy")
        if v not in ("tags", "headings", "both", "llm"):
            raise ValueError("strategy must be 'tags', 'headings', 'both', or 'llm'")
        return v


class SessionSummaryKnobs(_Knobs):
    # Only the rescue-leg knobs are eligible; the summary-generation knobs are
    # write-time and pinned to ambient. expansion_lookup_top_k stays >= 1 (the
    # core SessionSummaryConfig contract; rescue-off is a separate follow-up).
    expansion_lookup_top_k: int | None = None
    expansion_score_threshold: float | None = None
    expansion_rescue_weight: float | None = None

    @field_validator("expansion_lookup_top_k", mode="before")
    @classmethod
    def _lookup(cls, v: Any) -> Any:
        iv = _guard_int(v, "expansion_lookup_top_k")
        if iv < 1:
            raise ValueError("expansion_lookup_top_k must be >= 1")
        return iv

    @field_validator("expansion_score_threshold", "expansion_rescue_weight", mode="before")
    @classmethod
    def _floats(cls, v: Any, info: Any) -> Any:
        return _guard_float(v, info.field_name)


class ProfileKnobs(_Knobs):
    search: SearchKnobs = SearchKnobs()
    decay: DecayKnobs = DecayKnobs()
    mmr: MMRKnobs = MMRKnobs()
    access: AccessKnobs = AccessKnobs()
    importance: ImportanceKnobs = ImportanceKnobs()
    entity_boost: EntityBoostKnobs = EntityBoostKnobs()
    context_window: ContextWindowKnobs = ContextWindowKnobs()
    rerank: RerankKnobs = RerankKnobs()
    query_expansion: QueryExpansionKnobs = QueryExpansionKnobs()
    session_summary: SessionSummaryKnobs = SessionSummaryKnobs()


class RetrievalProfileDoc(BaseModel):
    """A validated, non-secret retrieval-profile document."""

    model_config = ConfigDict(extra="forbid", strict=True)

    schema_version: int
    kind: str
    name: str
    description: str | None = None
    knobs: ProfileKnobs = ProfileKnobs()

    @model_validator(mode="before")
    @classmethod
    def _guard_envelope(cls, data: Any) -> Any:
        """Guard the envelope before pydantic coerces it.

        Rejects the ``Literal``-style int trap (``True``/``1.0`` for
        ``schema_version``), secret-shaped field names at any depth, and the
        known pinned config sections — each with a controlled, value-free
        message.
        """
        if not isinstance(data, dict):
            return data
        # schema_version: strict + a plain-int type check (bool is an int
        # subclass and 1.0 == 1, so the annotation alone is not enough).
        if "schema_version" in data:
            sv = data["schema_version"]
            if type(sv) is not int or sv not in SUPPORTED_PROFILE_SCHEMA_VERSIONS:
                supported = ", ".join(str(v) for v in SUPPORTED_PROFILE_SCHEMA_VERSIONS)
                raise ValueError(f"schema_version must be one of: {supported}")
            # A section introduced in a later version cannot appear in an older
            # document — silently honoring it would give the document a
            # different meaning than its declared version promises.
            known = _SECTIONS_BY_VERSION[sv]
            newer = sorted(
                section
                for section in (data.get("knobs") or {})
                if isinstance(data.get("knobs"), dict)
                and section not in known
                and section in _SECTION_CLASSES
            )
            if newer:
                required_sv = min(
                    (
                        v
                        for v in SUPPORTED_PROFILE_SCHEMA_VERSIONS
                        if set(newer) <= _SECTIONS_BY_VERSION[v]
                    ),
                    default=PROFILE_SCHEMA_VERSION,
                )
                raise ValueError(
                    f"knobs section(s) {', '.join(newer)} require schema_version "
                    f"{required_sv}, document declares {sv}"
                )
            # Same rule at field granularity: a field introduced in a later
            # version cannot appear in an older document — canonicalization
            # would silently drop it, giving the document a different meaning
            # than its bytes say.
            knobs_data = data.get("knobs")
            if isinstance(knobs_data, dict):
                for section, fields in knobs_data.items():
                    if not isinstance(fields, dict):
                        continue
                    eligible_here = (
                        _eligible_fields(sv, section) if section in _ELIGIBLE_FIELDS else ()
                    )
                    current = _ELIGIBLE_FIELDS.get(section, ())
                    too_new = sorted(set(fields) & (set(current) - set(eligible_here)))
                    if too_new:
                        required_sv = min(
                            (
                                v
                                for v in SUPPORTED_PROFILE_SCHEMA_VERSIONS
                                if section in _SECTIONS_BY_VERSION[v]
                                and set(too_new) <= set(_eligible_fields(v, section))
                            ),
                            default=PROFILE_SCHEMA_VERSION,
                        )
                        raise ValueError(
                            f"knobs field(s) {', '.join(f'{section}.{f}' for f in too_new)} "
                            f"require schema_version {required_sv}, "
                            f"document declares {sv}"
                        )
        if data.get("kind") != PROFILE_KIND:
            raise ValueError(f"kind must be {PROFILE_KIND!r}")

        _reject_secret_keys(data)

        knobs = data.get("knobs")
        if isinstance(knobs, dict):
            for section in knobs:
                if section in _PINNED_SECTIONS:
                    raise ValueError(
                        f"section {section!r} is pinned to the ambient config "
                        "and cannot appear in a profile document"
                    )
        return data

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        if not _NAME_RE.fullmatch(v):
            raise ValueError("name must be 1-64 chars of [a-z0-9_-] starting with [a-z0-9]")
        # The charset cannot express a path, but it can still spell a
        # secret-shaped token (e.g. an ``sk-`` prefix), so scan it — name feeds
        # the experiment output and ordering.
        if scan(v):
            raise ValueError("name must not contain a secret-shaped value")
        return v

    @field_validator("description")
    @classmethod
    def _description(cls, v: str | None) -> str | None:
        if v is None:
            return None
        if len(v) > _DESCRIPTION_MAX_LEN:
            raise ValueError(f"description must be <= {_DESCRIPTION_MAX_LEN} characters")
        # Allow tab/newline/carriage-return so a note authored on Windows and
        # round-tripped as escaped "\r\n" in JSON is not rejected.
        if any(ord(c) < 32 and c not in "\t\n\r" for c in v):
            raise ValueError("description must not contain control characters")
        if "/" in v or "\\" in v or scan(v):
            raise ValueError("description must not contain a path or secret-shaped value")
        return v


def _reject_secret_keys(value: Any, *, path: str = "") -> None:
    """Recursively reject secret-shaped field names anywhere in the document."""
    if isinstance(value, dict):
        for key, child in value.items():
            if isinstance(key, str) and is_secret_key(key):
                loc = f"{path}.{key}" if path else key
                raise ValueError(f"secret-shaped field {loc!r} is not allowed")
            _reject_secret_keys(child, path=f"{path}.{key}" if path else str(key))
    elif isinstance(value, list):
        for i, child in enumerate(value):
            _reject_secret_keys(child, path=f"{path}[{i}]")


def _safe_validation_summary(exc: ValidationError) -> str:
    """Build an emit-safe error summary from a ValidationError.

    Uses only the field location and pydantic's message (which never echoes the
    offending value) — never ``err['input']`` — and the caller raises with
    ``from None`` so the chained cause cannot leak the input through a logged
    traceback.
    """
    parts = []
    for err in exc.errors():
        loc = ".".join(str(p) for p in err["loc"]) or "<root>"
        parts.append(f"{loc}: {err['msg']}")
    return "; ".join(parts)


def load_profile_document(data: Any) -> RetrievalProfileDoc:
    """Validate a parsed profile document.

    Runs the full validation surface — envelope guards, per-field type/shape
    discipline, and the section-constraint checks performed by
    :func:`canonicalize_profile` (positivity, range, pool bounds) — under one
    emit-safe error boundary. All failures raise
    :class:`~memtomem.errors.EvalCaseValidationError` with a message built from
    field locations only, never chaining the offending input.
    """
    try:
        doc = RetrievalProfileDoc.model_validate(data)
    except ValidationError as e:
        raise EvalCaseValidationError(
            f"invalid retrieval profile: {_safe_validation_summary(e)}"
        ) from None
    # Eagerly canonicalize so section-level constraint violations (e.g. a
    # negative top_k, max_pool < min_pool) surface here, under the same
    # boundary, rather than later at apply/fingerprint time.
    try:
        canonicalize_profile(doc)
    except ValidationError as e:
        raise EvalCaseValidationError(
            f"invalid retrieval profile: {_safe_validation_summary(e)}"
        ) from None
    return doc


def _normalize(value: Any) -> Any:
    """Deterministic float normalization (recurses into lists)."""
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        return 0.0 if value == 0 else value  # collapse -0.0
    if isinstance(value, list):
        return [_normalize(v) for v in value]
    return value


def canonicalize_profile(doc: RetrievalProfileDoc) -> dict[str, Any]:
    """Return the defaults-resolved, normalized eligible knob dict.

    For each eligible section the explicitly-set fields are fed through the real
    config section class — resolving every omitted knob to its package default
    and running that section's own validators — then the eligible fields are
    extracted and float-normalized. An omitted field and its explicitly-written
    default therefore produce the same canonical value.

    Only the sections its declared ``schema_version`` knows about are included,
    so a document written before a ranking stage existed keeps the exact
    canonical shape — and therefore the exact fingerprint — it had then.
    """
    sections = _SECTIONS_BY_VERSION[doc.schema_version]
    canonical: dict[str, Any] = {}
    for section, cls in _SECTION_CLASSES.items():
        if section not in sections:
            continue
        knobs = getattr(doc.knobs, section)
        set_fields = knobs.model_dump(exclude_none=True)
        resolved = cls(**set_fields)
        canonical[section] = {
            field: _normalize(getattr(resolved, field))
            for field in _eligible_fields(doc.schema_version, section)
        }
    return canonical


def profile_doc_fingerprint(doc: RetrievalProfileDoc) -> tuple[str, dict[str, Any]]:
    """Return ``(sha256, canonical_knobs)`` — the document's definition identity.

    Excludes ``name``/``description`` so renaming a profile does not change its
    identity. This is the portable, install-independent hash; the *effective*
    replay-condition hash remains
    :func:`~memtomem.quality.fingerprints.profile_fingerprint` over the applied
    config (which folds in the pinned ambient sections).
    """
    canonical = canonicalize_profile(doc)
    # The document's own version, not the build's: a v1 profile keeps the
    # identity it had before newer sections existed.
    payload = {"schema_version": doc.schema_version, "knobs": canonical}
    return _sha256_json(payload), canonical


def apply_profile(ambient: Mem2MemConfig, doc: RetrievalProfileDoc) -> Mem2MemConfig:
    """Return a candidate config: ambient with the profile's eligible knobs.

    Pure — ``ambient`` is never mutated. The eligible fields of each eligible
    section are replaced by the *same* defaults-resolved canonical values used
    by :func:`profile_doc_fingerprint`; every pinned field (tokenizer,
    cache_ttl, api_key, the summary-generation knobs) and every pinned section
    (embedding, llm, storage, indexing, namespace, …) is kept from ``ambient``.

    The result is produced by ``model_validate`` on a full payload rather than
    ``model_copy(update=...)``: model_copy would skip root validation and share
    untouched nested sections with ``ambient``, whereas ``model_validate``
    revalidates the whole config into an independent object. It is inherited
    from ``BaseModel`` and does not re-run ``BaseSettings`` environment loading.
    """
    canonical = canonicalize_profile(doc)
    payload = ambient.model_dump(mode="python")
    # Round-tripping a dumped config back through model_validate re-runs the
    # section before-validators, including deprecation shims that warn when a
    # deprecated field is present. Strip such fields so apply stays quiet. Today
    # rerank.top_k (migrated to rerank.min_pool, whose effective value is already
    # in the payload) is the only one; extend this list if another section grows
    # a deprecated-on-load field, or those apply calls will each emit a warning.
    if isinstance(payload.get("rerank"), dict):
        payload["rerank"].pop("top_k", None)
    for section, eligible_values in canonical.items():
        payload[section] = {**payload[section], **eligible_values}
    return type(ambient).model_validate(payload)


def _likely_rerank_model_provider(model: str) -> str | None:
    """Classify model IDs with a strong provider-specific signature.

    Unknown IDs intentionally stay unclassified: FastEmbed supports custom
    model registration and the local provider accepts an open Hugging Face
    model namespace, so this helper is an advisory heuristic, not a validator.
    """
    if model in FASTEMBED_RERANKER_SIZES:
        return "fastembed"
    if model.startswith("rerank-"):
        return "cohere"
    if model.startswith("cross-encoder/"):
        return "local"
    return None


def profile_warnings(config: Mem2MemConfig, doc: RetrievalProfileDoc) -> list[str]:
    """Non-fatal advisories about a profile that will run but may surprise.

    These are not errors — the profile is valid and replayable — but flag
    knob combinations whose effect is inert or nondeterministic so the
    experiment output can surface them.
    """
    warnings: list[str] = []
    if config.mmr.enabled and not config.search.enable_dense:
        # MMR diversifies over dense vectors; the pipeline skips it when dense
        # retrieval is off, so lambda_param is inert.
        warnings.append("mmr_inactive_dense_disabled")
    if (
        config.query_expansion.enabled
        and config.query_expansion.strategy == "llm"
        and not config.llm.enabled
    ):
        warnings.append("llm_strategy_without_provider")
    if config.rerank.enabled and config.rerank.provider == "cohere" and not config.rerank.api_key:
        warnings.append("rerank_cohere_without_api_key")
    if config.rerank.enabled:
        likely_provider = _likely_rerank_model_provider(config.rerank.model)
        if likely_provider is not None and likely_provider != config.rerank.provider:
            warnings.append("rerank_provider_model_mismatch")
    return sorted(warnings)
