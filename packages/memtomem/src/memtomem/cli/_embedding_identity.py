"""Change the embedding model in ``config.json`` and in the store together.

A store that records one model while the settings name another refuses every
write. ``mm init`` and ``mm setup`` both change the model without asking, so
both go through :func:`save_embedding_identity`.
"""

from __future__ import annotations

import asyncio
import copy
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import click

from memtomem._runtime_paths import scrub_text

if TYPE_CHECKING:
    from memtomem.config import Mem2MemConfig


def save_embedding_identity(config_path: Path, data: dict[str, Any]) -> bool:
    """Save *data* as ``config.json`` and stamp the store with its embedding model.

    The caller holds the config write lock and has validated *data*. The store,
    the one the next start will open, decides: when it holds vectors of another
    model, nothing is changed and the answer is ``False``. The file is replaced
    inside the store's transaction, so a failed save rolls the stamp back. Only
    a process killed, or a commit refused, right after the save leaves the two
    different; ``mm setup`` then brings them together.
    """
    from memtomem._store_identity import is_non_file_target
    from memtomem.config import _atomic_write_json, _ConfigFileSnapshot
    from memtomem.config_signature import _build_config

    saved = False

    def save() -> None:
        nonlocal saved
        _atomic_write_json(config_path, data)
        saved = True

    try:
        cfg = _build_config(
            quiet=True,
            strict_overrides=False,
            validate_profile=False,
            _override_snapshot=_ConfigFileSnapshot(config_path, data=copy.deepcopy(data)),
        )
        db_path = cfg.storage.sqlite_path.expanduser()
        if is_non_file_target(db_path) or not db_path.exists():
            save()
            return True
        return asyncio.run(_stamp_store(cfg, save))
    except Exception as exc:
        reason = scrub_text(str(exc)) or type(exc).__name__
        if saved:
            raise click.ClickException(
                f"The settings were saved, but the store could not be changed to match ({reason}). "
                "Until it is, adding memories is refused. Run `mm setup` to finish."
            ) from exc
        raise click.ClickException(
            f"The search model could not be changed ({reason}). The settings and the store are "
            "as they were. Fix that, then run the command again."
        ) from exc


async def _stamp_store(cfg: Mem2MemConfig, save: Callable[[], None]) -> bool:
    from memtomem.config import embedding_policy_fingerprint
    from memtomem.storage.sqlite_backend import SqliteBackend

    embedding = cfg.embedding
    policy = embedding_policy_fingerprint(embedding)
    # Opened without the policy: a store that records none would be given it.
    storage = SqliteBackend(
        cfg.storage,
        dimension=embedding.dimension,
        embedding_provider=embedding.provider,
        embedding_model=embedding.model,
        strict_dim_check=False,
        fts_tokenizer=cfg.search.tokenizer,
    )
    await storage.initialize()
    try:
        stored = await storage.read_embedding_stamp_fresh()
        if storage.embedding_mismatch is None and stored["policy_fingerprint"] in ("", policy):
            save()
            return True
        return await storage.restamp_vectorless_store(
            stored,
            before_commit=save,
            dimension=embedding.dimension,
            provider=embedding.provider,
            model=embedding.model,
            policy_fingerprint=policy,
            max_sequence_tokens=embedding.max_sequence_tokens,
        )
    finally:
        await storage.close()
