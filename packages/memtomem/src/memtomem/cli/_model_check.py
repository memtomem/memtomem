"""Whether the local embedding model a setup chose can be used on this machine.

An ONNX model is downloaded on first use. With the E5 default even keyword
search needs it, because its tokenizer sets the chunk budget at startup. A
setup that saves such a config while the model host is blocked therefore leaves
a store where every add and search fails, so setup asks here first.
"""

from __future__ import annotations

import contextlib
import importlib.util
import os
import re
from pathlib import Path

import click

from memtomem._runtime_paths import scrub_text

#: Settings that decide the model outside the wizard's choice. With one of them
#: set, falling back in ``config.json`` would not change what runs.
_MODEL_ENV = tuple(
    f"MEMTOMEM_EMBEDDING{field}" for field in ("", "__PROVIDER", "__MODEL", "__ONNX_VARIANT")
)
_PROBE_TIMEOUT_S = 10.0


def model_set_by_environment() -> bool:
    names = {name.upper() for name in os.environ}
    return any(name in names for name in _MODEL_ENV)


def model_cached(model: str) -> bool:
    from memtomem.embedding.aliases import resolve_embedder_id
    from memtomem.embedding.fastembed_cache import resolve_fastembed_cache_dir
    from memtomem.embedding.readiness import model_snapshot_present

    try:
        return model_snapshot_present(resolve_fastembed_cache_dir(), resolve_embedder_id(model))
    except Exception:
        return False


def hide_download_bars() -> None:
    """Stop the hub's progress bars, which also flash past for a cached model."""
    with contextlib.suppress(ImportError):
        from huggingface_hub.utils import disable_progress_bars

        disable_progress_bars()


def _load_model(model: str, dimension: int) -> None:
    """Download the model if needed and load it once, as the first query would."""
    from memtomem.config import EmbeddingConfig
    from memtomem.embedding.factory import create_embedder

    embedder = create_embedder(EmbeddingConfig(provider="onnx", model=model, dimension=dimension))
    embedder._get_model()  # type: ignore[attr-defined]


def _probe_model_host(model: str) -> None:
    """Ask the model host for one byte of the model file; raise when it refuses."""
    from huggingface_hub import get_hf_file_metadata, get_session, hf_hub_url

    from memtomem.embedding.aliases import resolve_embedder_id
    from memtomem.embedding.hub_telemetry import hub_telemetry_off
    from memtomem.embedding.readiness import _cache_spec

    spec = _cache_spec(resolve_embedder_id(model))
    filename = spec.model_files[0] if spec.model_files else "config.json"
    with hub_telemetry_off():
        metadata = get_hf_file_metadata(
            hf_hub_url(spec.repo, filename, revision=spec.revision), timeout=_PROBE_TIMEOUT_S
        )
        # The file itself is served by another host, which a proxy can block alone.
        with get_session().stream(
            "GET",
            metadata.location,
            headers={"Range": "bytes=0-0"},
            timeout=_PROBE_TIMEOUT_S,
            follow_redirects=True,
        ) as response:
            response.raise_for_status()


def _shown(exc: BaseException) -> str:
    """The first line of *exc*, without addresses: a proxy URL can hold a password."""
    first = (str(exc).splitlines() or [""])[0]
    return scrub_text(re.sub(r"\S*(?:://|@)\S*", "<address>", first))


def _reason(exc: BaseException) -> str:
    """One line naming why the model is unavailable, without URLs or credentials."""
    seen: set[int] = set()
    link: BaseException | None = exc
    names: list[str] = []
    while link is not None and id(link) not in seen:
        seen.add(id(link))
        name = type(link).__name__
        names.append(name)
        status = getattr(getattr(link, "response", None), "status_code", None)
        if isinstance(status, int):
            return f"the model host answered HTTP {status}"
        if name == "ProxyError":
            return f"the proxy refused the connection to the model host ({_shown(link)[:60]})"
        link = link.__cause__ or link.__context__
    if "OfflineModeIsEnabled" in names:
        return "HF_HUB_OFFLINE is set and the model is not downloaded yet"
    if {"ConnectError", "ConnectTimeout", "ReadTimeout", "LocalEntryNotFoundError"} & set(names):
        return "the model host huggingface.co could not be reached"
    return f"{type(exc).__name__}: {_shown(exc)[:200]}"


def local_model_problem(model: str, dimension: int, *, download: bool) -> str | None:
    """Why the local ONNX *model* cannot be used, or ``None`` when it can.

    With *download* the model is fetched and loaded, which is the only complete
    answer. Without it, a cached model passes and a missing one is only asked
    for, so a scripted run does not wait for hundreds of megabytes. ``None``
    also covers an environment without the ``onnx`` extra: that has its own
    report, and this interpreter cannot answer for another one.
    """
    if importlib.util.find_spec("fastembed") is None:
        return None
    if model_cached(model) and not download:
        return None
    try:
        if download:
            if model_cached(model):
                hide_download_bars()
            _load_model(model, dimension)
        else:
            _probe_model_host(model)
    except KeyboardInterrupt:
        click.echo()
        return "the download was cancelled"
    except Exception as exc:
        return _reason(exc)
    return None


def store_holds_dense_chunks(db_path: Path) -> bool:
    """Whether *db_path* already holds chunks under a dense embedding stamp.

    Such a store keeps its config when the model is unavailable: naming another
    identity would ask for a reset that deletes its vectors. A store that cannot
    be read counts as one.
    """
    import sqlite3
    from contextlib import closing

    from memtomem.storage.sqlite_helpers import sqlite_file_uri

    if not db_path.exists():
        return False
    try:
        uri = sqlite_file_uri(db_path.resolve(), mode="ro")
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
            row = db.execute(
                "SELECT value FROM _memtomem_meta WHERE key = 'embedding_dimension'"
            ).fetchone()
            if row is None or int(row[0]) == 0:
                return False
            return db.execute("SELECT 1 FROM chunks LIMIT 1").fetchone() is not None
    except (sqlite3.Error, ValueError):
        return True
