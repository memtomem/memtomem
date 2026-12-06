"""The multilingual reranker's reviewed INT8 export and tokenizer (#2655)."""

import hashlib
from pathlib import Path

from memtomem.embedding.fastembed_cache import fastembed_offline

GTE_MULTILINGUAL_RERANKER = "onnx-community/gte-multilingual-reranker-base"
GTE_REVISION = "ee64367e35a2db0da46bb6497e13a18f8bd585cb"
GTE_GRAPH = "onnx/model_int8.onnx"
# SHA-256 of each file FastEmbed opens at this revision.
GTE_SHA256 = {
    GTE_GRAPH: "ccf51dba7f8aa9205753761cfaa68c55f741792501463a3bf25d7e5bcdac7c35",
    "config.json": "dfa5713436ecb4616eaa576795c8d3efd1f03122031a1ad4973d0b6b7e7edfd3",
    "tokenizer.json": "3ffb37461c391f096759f4a9bbbc329da0f36952f88bab061fcf84940c022e98",  # gitleaks:allow
    "tokenizer_config.json": "6f00514620aff01ba8b7291b2394e98daca5be264cb743805232d9ae27494b2a",  # gitleaks:allow
    "special_tokens_map.json": "8c785abebea9ae3257b61681b4e6fd8365ceafde980c21970d001e834cf10835",  # gitleaks:allow
}


def gte_reranker_snapshot(cache_dir: Path) -> Path:
    try:
        return _verified_snapshot(cache_dir, local_files_only=True)
    except FileNotFoundError:
        # A Hub cache miss (LocalEntryNotFoundError), or a missing runtime file
        # in a snapshot that the Hub returned without a cached tree listing.
        if fastembed_offline():
            raise
    return _verified_snapshot(cache_dir, local_files_only=False)


def _verified_snapshot(cache_dir: Path, *, local_files_only: bool) -> Path:
    from huggingface_hub import snapshot_download

    files = list(GTE_SHA256)
    if not local_files_only:
        # Preserve the model card and any licensing material on download.
        # Caches populated by FastEmbed can lack the card and still run offline.
        files.extend(("README.md", "LICENSE*", "NOTICE*", "COPYING*"))
    snapshot = Path(
        snapshot_download(
            GTE_MULTILINGUAL_RERANKER,
            revision=GTE_REVISION,
            cache_dir=str(cache_dir),
            allow_patterns=files,
            local_files_only=local_files_only,
        )
    )
    for name, expected in GTE_SHA256.items():
        with (snapshot / name).open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                raise OSError(
                    f"Checksum mismatch for {GTE_MULTILINGUAL_RERANKER}@{GTE_REVISION}/{name}"
                )
    return snapshot
