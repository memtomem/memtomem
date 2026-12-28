"""Pinned CPU model contracts, independent of inference/model allocation."""

from __future__ import annotations

import errno
import hashlib
import json
import platform
import stat
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING

from memtomem._file_access import expand_setting_path
from memtomem.embedding.aliases import resolve_embedder_id
from memtomem.embedding.hub_telemetry import hub_telemetry_off
from memtomem.embedding.memtomem_small import (
    MEMTOMEM_SMALL_MODEL,
    MEMTOMEM_SMALL_TOKENIZER,
    is_memtomem_small,
    memtomem_small_snapshot,
)

if TYPE_CHECKING:
    from memtomem.config import Mem2MemConfig

E5_MODEL = "intfloat/multilingual-e5-small"
E5_REVISION = "614241f622f53c4eeff9890bdc4f31cfecc418b3"
E5_TOKENIZER = f"model:{E5_MODEL}@{E5_REVISION}"
E5_TOKENIZER_SHA256 = "0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39"
E5_MODEL_SHA256 = "ca456c06b3a9505ddfd9131408916dd79290368331e7d76bb621f1cba6bc8665"
# The other files of the pinned snapshot FastEmbed reads. A revision is immutable on
# the Hub, but a cached copy is not, so each is checked like the model and tokenizer.
# These are public file digests; gitleaks' generic-api-key rule reads a hex value under a
# name containing "token" as a key, hence the allow markers.
E5_AUXILIARY_SHA256 = {
    "config.json": "69137736cab8b8903a07fe8afaafdda25aac55415a12a55d1bffa9f581abf959",
    "tokenizer_config.json": "a1d6bc8734a6f635dc158508bef000f8e2e5a759c7d92f984b2c86e5ff53425b",  # gitleaks:allow
    "special_tokens_map.json": "d05497f1da52c5e09554c0cd874037a083e1dc1b9cfd48034d1c717f1afc07a7",  # gitleaks:allow
}
CPU_VARIANTS = ("fp32", "int8-arm64", "int8-avx2", "int8-avx512", "int8-avx512-vnni")

BGE_M3_MODEL = "BAAI/bge-m3"

MINILM_MODEL = "sentence-transformers/all-MiniLM-L6-v2"
# FastEmbed downloads this model from ``MINILM_REPO`` at its current head.
# The revision after this one raised the tokenizer's truncation to 256 tokens
# but kept ``padding: Fixed(128)``, so a batch whose texts no longer share one
# length (any over 128 tokens) comes out ragged and fails inside FastEmbed.
# Pinning keeps truncation at 128, as MiniLM behaved before that revision.
MINILM_REPO = "qdrant/all-MiniLM-L6-v2-onnx"
MINILM_REVISION = "5f1b8cd78bc4fb444dd171e59b18f3a3af89a079"
# Every file of that revision FastEmbed reads, checked like the E5 snapshot's.
MINILM_SHA256 = {
    "model.onnx": "bbd7b466f6d58e646fdc2bd5fd67b2f5e93c0b687011bd4548c420f7bd46f0c5",
    "config.json": "1b4d8e2a3988377ed8b519a31d8d31025a25f1c5f8606998e8014111438efcd7",
    "tokenizer.json": "da0e79933b9ed51798a3ae27893d3c5fa4a201126cef75586296df9b4d2c62a0",  # gitleaks:allow
    "tokenizer_config.json": "bd2e06a5b20fd1b13ca988bedc8763d332d242381b4fbc98f8fead4524158f79",  # gitleaks:allow
    "special_tokens_map.json": "5d5b662e421ea9fac075174bb0688ee0d9431699900b90662acd44b2a350503a",  # gitleaks:allow
}


def is_e5(model: str) -> bool:
    # Resolve the way the loader does, so every spelling FastEmbed would load
    # as E5 gets the E5 profile, fingerprint and pinned snapshot (#2602).
    return resolve_embedder_id(model) == E5_MODEL


def has_chunk_profile(model: str) -> bool:
    """Whether this ONNX model generates its own chunk budget (E5 and memtomem's own).

    Both take 512 tokens, the same role prefixes and refuse an oversized passage.
    """
    return is_e5(model) or is_memtomem_small(model)


def is_bge_m3(model: str) -> bool:
    # Same fold as ``is_e5``: every spelling the loader resolves to BGE-M3 may
    # use its quantized CPU profiles (#2608).
    return resolve_embedder_id(model) == BGE_M3_MODEL


def e5_contract_error(
    model: str, dimension: int, max_sequence_tokens: int, *, auto_selected: bool = False
) -> str | None:
    """Why an ONNX E5 configuration cannot load, or ``None`` when it can.

    Shared by ``EmbeddingConfig``'s validator and the loader. Sections do not
    validate assignment, so a model assigned after construction reaches the
    loader without the E5 defaults the validator would have applied.

    ``auto_selected`` says the caller filled E5 into an empty ``model``; the
    message then says so and names how to fix it.
    """
    if not is_e5(model):
        return None
    spelled = "" if model in ("multilingual-e5-small", E5_MODEL) else f" ({model!r} is {E5_MODEL})"
    if dimension != 384:
        field, required = "dimension", 384
    elif max_sequence_tokens != 512:
        field, required = "max_sequence_tokens", 512
    else:
        return None
    message = f"multilingual-e5-small requires {field}={required}{spelled}"
    if auto_selected:
        # The dimension goes with the model: ``model`` alone can leave it at 0.
        message += (
            " (embedding.model is empty, so multilingual-e5-small was selected automatically; "
            "set embedding.model and embedding.dimension for the model you intend, "
            f"for example bge-m3 and 1024, or remove embedding.{field})"
        )
    return message


def is_minilm(model: str) -> bool:
    # FastEmbed matches model ids case-insensitively, so a differently cased
    # id must not slip past the pin to the repository head.
    return model.lower() in ("all-minilm-l6-v2", MINILM_MODEL.lower())


class ChecksumMismatchError(ValueError):
    """A pinned file has other contents. The message holds no path."""


# Sized for every pinned snapshot in one process: E5, MiniLM and EmbeddingGemma 2
# check five files each, memtomem's own model two.
@lru_cache(maxsize=32)
def _verify_file(path: Path, mtime: int, size: int, expected: str) -> None:
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
            raise ChecksumMismatchError("Pinned model artifact checksum mismatch")


def verify_pinned_files(root: Path, pins: Mapping[str, str]) -> None:
    """Raise ``ValueError`` unless every file named in *pins* has its SHA-256."""
    for name, expected in pins.items():
        path = root / name
        info = path.stat()
        if not stat.S_ISREG(info.st_mode):
            # Opening a pipe would wait for a writer. Not ``FileNotFoundError``, which
            # makes ``pinned_snapshot`` download again.
            raise OSError(errno.EINVAL, "not a regular file", str(path))
        _verify_file(path, info.st_mtime_ns, info.st_size, expected)


def pinned_snapshot(
    repo: str, revision: str, pins: Mapping[str, str], cache_dir: Path | None
) -> Path:
    """The pinned files of a Hub revision, from a complete cache, else downloaded.

    ``None`` is the default cache directory. It is created only once ``huggingface_hub``
    is known to be installed, so a directory error never hides the install guidance.
    """
    try:
        import huggingface_hub  # noqa: F401
    except ModuleNotFoundError as exc:
        if exc.name != "huggingface_hub":
            raise
        from memtomem.embedding._dependencies import missing_onnx_dependency

        raise missing_onnx_dependency(exc.name) from exc

    from memtomem.embedding.fastembed_cache import fastembed_offline, resolve_fastembed_cache_dir
    from memtomem.embedding.hub_locks import prepare_hub_locks

    if cache_dir is None:
        cache_dir = resolve_fastembed_cache_dir()

    def snapshot(*, local_files_only: bool) -> Path:
        from huggingface_hub import snapshot_download

        files = list(pins)
        if not local_files_only:
            # Keep the model card and any licensing material with the weights.
            files.extend(("README.md", "LICENSE*", "NOTICE*"))
        root = Path(
            snapshot_download(
                repo,
                revision=revision,
                cache_dir=str(cache_dir),
                allow_patterns=files,
                local_files_only=local_files_only,
            )
        )
        verify_pinned_files(root, pins)
        return root

    prepare_hub_locks(cache_dir)
    with hub_telemetry_off():
        try:
            return snapshot(local_files_only=True)
        except FileNotFoundError as exc:
            # A Hub cache miss, or a file missing from a partial snapshot, whose error
            # names the cache directory.
            if fastembed_offline():
                raise FileNotFoundError(
                    f"the files of {repo} are not complete in the model cache, and "
                    "HF_HUB_OFFLINE is set; unset it and load the model once"
                ) from exc
        return snapshot(local_files_only=False)


def is_tokenizer_identifier(value: str) -> bool:
    """Whether :func:`resolve_tokenizer` reads ``value`` as a model id, not a path."""
    return value in (E5_TOKENIZER, MEMTOMEM_SMALL_TOKENIZER)


def resolve_tokenizer(path: str) -> Path:
    if not is_tokenizer_identifier(path):
        return expand_setting_path("indexing.chunk_tokenizer_path", path).resolve()
    if path == MEMTOMEM_SMALL_TOKENIZER:
        return memtomem_small_snapshot("") / "tokenizer.json"
    try:
        from huggingface_hub import hf_hub_download
    except ModuleNotFoundError as exc:
        if exc.name != "huggingface_hub":
            raise
        from memtomem.embedding._dependencies import missing_onnx_dependency

        raise missing_onnx_dependency(exc.name) from exc

    from memtomem.embedding.fastembed_cache import resolve_fastembed_cache_dir
    from memtomem.embedding.hub_locks import prepare_hub_locks

    cache_dir = resolve_fastembed_cache_dir()
    prepare_hub_locks(cache_dir)
    with hub_telemetry_off():
        resolved = Path(
            hf_hub_download(
                E5_MODEL,
                "tokenizer.json",
                revision=E5_REVISION,
                cache_dir=str(cache_dir),
            )
        )
    stat = resolved.stat()
    _verify_file(resolved, stat.st_mtime_ns, stat.st_size, E5_TOKENIZER_SHA256)
    return resolved


def e5_snapshot() -> Path:
    try:
        from huggingface_hub import snapshot_download
    except ModuleNotFoundError as exc:
        if exc.name != "huggingface_hub":
            raise
        from memtomem.embedding._dependencies import missing_onnx_dependency

        raise missing_onnx_dependency(exc.name) from exc

    from memtomem.embedding.fastembed_cache import resolve_fastembed_cache_dir
    from memtomem.embedding.hub_locks import prepare_hub_locks

    cache_dir = resolve_fastembed_cache_dir()
    prepare_hub_locks(cache_dir)
    with hub_telemetry_off():
        snapshot = Path(
            snapshot_download(
                E5_MODEL,
                revision=E5_REVISION,
                cache_dir=str(cache_dir),
                allow_patterns=[
                    "onnx/model.onnx",
                    "config.json",
                    "tokenizer.json",
                    "tokenizer_config.json",
                    "special_tokens_map.json",
                ],
            )
        )
    resolve_tokenizer(E5_TOKENIZER)
    pins = {"onnx/model.onnx": E5_MODEL_SHA256, **E5_AUXILIARY_SHA256}
    for name, expected in pins.items():
        path = snapshot / name
        stat = path.stat()
        _verify_file(path, stat.st_mtime_ns, stat.st_size, expected)
    return snapshot


def minilm_snapshot() -> Path:
    """Download (or reuse) the pinned MiniLM files FastEmbed loads."""
    try:
        from huggingface_hub import snapshot_download
    except ModuleNotFoundError as exc:
        if exc.name != "huggingface_hub":
            raise
        from memtomem.embedding._dependencies import missing_onnx_dependency

        raise missing_onnx_dependency(exc.name) from exc

    from memtomem.embedding.fastembed_cache import resolve_fastembed_cache_dir
    from memtomem.embedding.hub_locks import prepare_hub_locks

    cache_dir = resolve_fastembed_cache_dir()
    prepare_hub_locks(cache_dir)
    with hub_telemetry_off():
        snapshot = Path(
            snapshot_download(
                MINILM_REPO,
                revision=MINILM_REVISION,
                cache_dir=str(cache_dir),
                allow_patterns=[
                    "model.onnx",
                    "config.json",
                    "tokenizer.json",
                    "tokenizer_config.json",
                    "special_tokens_map.json",
                ],
            )
        )
    for name, expected in MINILM_SHA256.items():
        path = snapshot / name
        stat = path.stat()
        _verify_file(path, stat.st_mtime_ns, stat.st_size, expected)
    return snapshot


def _profile_tokenizer_path(config: Mem2MemConfig) -> str:
    if is_memtomem_small(config.embedding.model):
        if not config.embedding.onnx_artifact_path:
            return MEMTOMEM_SMALL_TOKENIZER
    elif config.embedding.onnx_variant == "fp32":
        return E5_TOKENIZER
    artifact = expand_setting_path(
        "embedding.onnx_artifact_path", config.embedding.onnx_artifact_path
    )
    return str((artifact / "tokenizer.json").resolve())


# The indexing fields a model profile derives. ``fill_e5_defaults`` sets them
# for E5 and restores the generic values for any other identity; every other
# indexing field is independent of the embedding identity.
PROFILE_INDEXING_FIELDS = (
    "hard_max_chunk_tokens",
    "chunk_context_tokens",
    "chunk_model_tokens",
    "chunk_tokenizer_path",
    "max_chunk_tokens",
    "target_chunk_tokens",
    "min_chunk_tokens",
    "chunk_overlap_tokens",
    "chunk_input_prefix",
)


def e5_indexing_defaults(config: Mem2MemConfig) -> dict[str, object]:
    """The indexing values the E5 profile generates for *config*'s identity.

    memtomem's own small model has the same limits and prefixes, so it uses the
    same values with its own tokenizer. Empty for any other identity. Loaders validate a section's explicit
    values on top of these, so a budget that is valid under E5 (e.g.
    ``max_chunk_tokens=320`` against the generated ``target_chunk_tokens=320``)
    is not judged against the generic defaults.
    """
    if config.embedding.provider.lower() != "onnx" or not has_chunk_profile(config.embedding.model):
        return {}
    return {
        "hard_max_chunk_tokens": 384,
        "chunk_context_tokens": 96,
        "chunk_model_tokens": 512,
        "chunk_tokenizer_path": _profile_tokenizer_path(config),
        "max_chunk_tokens": 384,
        "target_chunk_tokens": 320,
        "min_chunk_tokens": 96,
        "chunk_overlap_tokens": 0,
        "chunk_input_prefix": "passage: ",
    }


def fill_e5_defaults(config: Mem2MemConfig) -> None:
    """Fill generated values without requiring a runnable configuration.

    A comparison baseline omits config.json, including overrides that repair
    incompatible lower-layer budgets. Preserve those explicit values for
    comparison; only a complete runtime load should validate their combination.
    """
    defaults = e5_indexing_defaults(config)
    if not defaults:
        # A later precedence layer may replace an automatically selected E5.
        # Remove only generated values; explicit budgets remain untouched.
        #
        # The condition is "this config has no profile" — already established by the
        # branch above — never "the prefix still looks generated". Keying on the
        # prefix let an operator who exports
        # ``MEMTOMEM_INDEXING__CHUNK_INPUT_PREFIX="passage: "`` (marking that one
        # field *set*) and then selects bge-m3 keep the whole generated E5 budget:
        # ``hard_max_chunk_tokens=384``, ``chunk_model_tokens=512`` and the E5
        # tokenizer, under a 1024-token BGE-M3 embedder whose checksum guard in
        # ``validate_budget_configuration`` is skipped for non-E5 models. Each
        # field is still individually protected by its own ``model_fields_set``
        # check below, so explicit values survive either way.
        from memtomem.config import IndexingConfig

        baseline = IndexingConfig()
        for key in PROFILE_INDEXING_FIELDS:
            if key not in config.indexing.model_fields_set:
                object.__setattr__(config.indexing, key, getattr(baseline, key))
        return
    for key, value in defaults.items():
        if key not in config.indexing.model_fields_set:
            object.__setattr__(config.indexing, key, value)


def apply_e5_defaults(config: Mem2MemConfig) -> None:
    """Fill unspecified profile values and validate the complete configuration."""
    fill_e5_defaults(config)
    if config.embedding.provider.lower() != "onnx" or not has_chunk_profile(config.embedding.model):
        # A loader validates an indexing section against the identity selected
        # when it applies; a later layer may switch away from E5 and restore
        # generic values around those explicit budgets. Check the result.
        type(config.indexing).model_validate(config.indexing.model_dump())
        return
    tokenizer_path = _profile_tokenizer_path(config)
    name = "E5" if is_e5(config.embedding.model) else MEMTOMEM_SMALL_MODEL
    if config.indexing.chunk_input_prefix != "passage: ":
        raise ValueError(f"{name} chunk_input_prefix must be 'passage: '")
    if config.indexing.chunk_model_tokens > 512 or not config.indexing.hard_max_chunk_tokens:
        raise ValueError(f"{name} requires exact chunk budgets with chunk_model_tokens <= 512")
    if config.indexing.chunk_tokenizer_path != tokenizer_path:
        raise ValueError(
            f"{name} requires its pinned model tokenizer; migrate the chunk configuration"
        )
    # Attribute assignment intentionally avoids recursive Pydantic validation;
    # validate the completed profile once, including explicit soft overrides.
    type(config.indexing).model_validate(config.indexing.model_dump())


class ArtifactChangedError(ValueError):
    """The artifact's manifest is not the one the caller took its identity from."""


def artifact_manifest(
    directory: str, model: str, variant: str, *, expected_digest: str | None = None
) -> dict[str, object]:
    """Validate a locally exported artifact before trusting its identity.

    *expected_digest* is a :func:`variant_identity` result the manifest must still have.
    """
    root = expand_setting_path("embedding.onnx_artifact_path", directory).resolve()
    raw = (root / "manifest.json").read_bytes()
    if expected_digest is not None and hashlib.sha256(raw).hexdigest() != expected_digest:
        raise ArtifactChangedError("ONNX artifact manifest changed")
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("ONNX artifact manifest must be a JSON object")
    if data.get("model") != model or data.get("variant") != variant:
        raise ValueError("ONNX artifact model/variant does not match configuration")
    if data.get("schema") != 1 or data.get("precision") != "int8":
        raise ValueError("Unsupported ONNX artifact manifest schema or precision")
    if model == E5_MODEL and data.get("revision") != E5_REVISION:
        raise ValueError("E5 artifact must use the pinned model revision")
    arch = platform.machine().lower()
    expected = "arm64" if variant == "int8-arm64" else "x86_64"
    actual = {"aarch64": "arm64", "amd64": "x86_64"}.get(arch, arch)
    if actual != expected:
        raise ValueError(f"ONNX variant {variant} is not approved for CPU architecture {arch}")
    hashes = data.get("files")
    if not isinstance(hashes, dict) or "model.onnx" not in hashes or "tokenizer.json" not in hashes:
        raise ValueError("ONNX artifact manifest is incomplete")
    for name, expected_hash in hashes.items():
        path = (root / name).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError("ONNX artifact file is missing or escapes its directory")
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest != expected_hash:
            raise ValueError(f"ONNX artifact checksum mismatch: {name}")
    if model == E5_MODEL:
        if hashes["tokenizer.json"] != E5_TOKENIZER_SHA256:
            raise ValueError("E5 artifact tokenizer differs from its chunk-budget tokenizer")
    return data


def variant_identity(directory: str) -> str:
    """Hash the declared manifest without loading or hashing model weights.

    ``embedding_policy_fingerprint`` reads like a pure helper and is called from
    storage init, ``mm status`` and indexing decisions, so a missing or
    unreadable artifact directory must surface as a configuration error rather
    than an ``OSError`` escaping a function whose callers expect a string.
    ``.resolve()`` matches ``artifact_manifest``, so the two agree on which file
    a given configured path names.
    """
    manifest = (
        expand_setting_path("embedding.onnx_artifact_path", directory).resolve() / "manifest.json"
    )
    try:
        return hashlib.sha256(manifest.read_bytes()).hexdigest()
    except OSError as exc:
        raise ValueError(
            f"ONNX artifact manifest is unreadable at {manifest}: {exc.strerror or exc}"
        ) from exc
