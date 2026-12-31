"""Detect on-disk config changes without reading the files.

Both long-running processes need to notice that someone else edited
``~/.memtomem/config.json`` or a ``config.d`` fragment: ``mm web`` reloads its
whole config from it (``web/hot_reload.py``), and the MCP server reconciles its
watched index roots from it (``server/context.py``, issue #2186). The stat-level
signature and the strict config rebuild live here so neither has to import the
other — ``server/`` deliberately depends on nothing under ``web/``.

Nothing here holds state: callers keep their own last-seen signature.
"""

from __future__ import annotations

import logging
import warnings
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from memtomem import config as _config_module
from memtomem.config import (
    MUTABLE_FIELDS,
    EmbeddingConfig,
    Mem2MemConfig,
    _ConfigFileSnapshot,
    _apply_config_fragments,
    _apply_override_snapshot,
    _read_config_file,
    _read_config_fragments,
    load_config_d,
    load_config_overrides,
)

logger = logging.getLogger(__name__)


def _override_path() -> Path:
    """Resolve through the loaders' path authority, including custom paths."""
    return _config_module._override_path()


def _config_d_path() -> Path:
    return _config_module._config_d_path()


# A tuple of (path_str, mtime_ns) pairs sorted by path, including a sentinel for
# the config.d directory itself so newly created / removed fragments are
# detected even when their own files weren't touched.
Signature = tuple[tuple[str, int], ...]


def current_signature() -> Signature:
    """Build the composite ``(path, mtime_ns)`` signature for config state.

    Includes ``~/.memtomem/config.json`` plus every ``~/.memtomem/config.d/
    *.json`` entry plus the directory mtime itself. Missing files contribute
    a ``-1`` mtime rather than being skipped, so their appearance or removal
    still changes the signature.

    Cost is one ``stat`` for ``config.json``, one ``iterdir`` of ``config.d``,
    and one ``stat`` per fragment — no file is read. Callers on a hot path
    (every MCP tool call, every web request) pay that and nothing more.
    """
    entries: list[tuple[str, int]] = []

    override = _override_path()
    entries.append((str(override), _stat_mtime_ns(override)))

    d_path = _config_d_path()
    entries.append((str(d_path), _stat_mtime_ns(d_path) if d_path.is_dir() else -1))
    try:
        fragments = (
            sorted(p for p in d_path.iterdir() if p.is_file() and p.suffix == ".json")
            if d_path.is_dir()
            else []
        )
    except OSError as exc:
        # The directory can be replaced or removed between the ``is_dir`` and
        # the walk. Callers sample this on a hot path (every MCP tool call), so
        # a concurrent directory swap must not raise into whatever they were
        # doing — the directory's own mtime entry above already moved, so the
        # signature still reads as changed and the next sample retries.
        logger.warning("Listing %s during a config-change check failed: %s", d_path, exc)
        fragments = []
    for frag in fragments:
        entries.append((str(frag), _stat_mtime_ns(frag)))

    return tuple(entries)


def _stat_mtime_ns(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except FileNotFoundError:
        return -1
    except OSError as exc:
        logger.warning("stat(%s) failed during config-change check: %s", path, exc)
        return -1


def get_config_mtime_ns() -> int:
    """Return the current ``config.json`` mtime in ns, or ``-1`` if missing."""
    return _stat_mtime_ns(_override_path())


def build_fresh_config(
    *,
    migrate: bool = True,
    strict_fragments: bool = False,
    strict_overrides: bool = True,
    quiet: bool = False,
    validate_profile: bool = True,
    _override_snapshot: _ConfigFileSnapshot | None = None,
) -> Mem2MemConfig:
    """Replay the canonical config load path.

    Defaults (+ env via pydantic-settings) → ``config.d`` fragments →
    ``config.json`` overrides. By default, raises on ``config.json`` JSON / OS
    errors so a hot reader can switch to fail-closed mode.

    ``migrate=False`` skips the legacy ``auto_discover`` → explicit
    ``memory_dirs`` migration, which **writes** ``config.json``. A caller that
    only wants to look at the current config — as opposed to one standing in
    for startup — must pass it: re-reading on a hot path would otherwise turn
    into a surprise write to the user's config file.

    :func:`load_config_overrides` itself swallows parse errors with a warning
    log — startup historically wanted to boot with defaults rather than crash
    on a bad user file. A reader that re-reads the file mid-process needs the
    opposite: silently getting defaults back would read a broken file as
    "every setting was reset", which the next save would then write back, and
    which a roots-reconciler would act on by unwatching every directory. So
    ``config.json`` is pre-parsed here before delegating.

    ``strict_overrides`` covers two levels. The pre-parse below is file-level:
    the whole override file is unreadable or is not an object. The same flag
    is then forwarded to the loader as section-level strictness, so a section
    whose cross-field validation fails raises instead of silently leaving the
    pre-override baseline in place — a stale ``embedding.dimension`` used to
    put a re-reader on ``provider="none"`` with nothing but a log line
    (#2385 item 3). Field-level skips stay tolerant in both modes; see
    :func:`load_config_overrides` for that boundary.

    ``strict_overrides=False`` preserves the historical tolerant startup
    behavior: a malformed ``config.json`` is logged and ignored, and a
    rejected section is recorded in ``cfg.load_diagnostics`` for the status
    and config surfaces to report. It is for handshake-time service
    discovery, where refusing the whole MCP handshake would also make
    repair/status tools unreachable.

    ``strict_fragments=True`` extends strictness to the ``config.d``
    fragments, which :func:`load_config_d` otherwise logs and skips one at a
    time. It is passed down to the loader rather than pre-checked here, so it
    covers every skip the loader can make — a fragment whose JSON parses but
    whose ``memory_dirs`` is a string, say — and does it on the same read the
    config is built from, leaving no window for a write to land between a
    validation pass and the real one.
    ``quiet=True`` suppresses fragment warnings, matching ``load_config_d``;
    validation failures and override diagnostics keep their existing behavior.

    ``validate_profile=False`` skips final profile validation after the file
    layers, so diagnostics can display invalid file settings. Construction-time
    environment validation is unchanged. Runtime readers must retain the default.

    ``_override_snapshot`` is ``config.json`` as the caller already read it, for
    one that migrates later and must compare with exactly what was loaded.

    In a shared daemon, a relative configured path raises
    :class:`~memtomem.config.RelativeConfigPathError` here, so every rebuild a
    running server performs (handshake, first initialization, root
    reconciliation) refuses it in one place.
    """
    cfg = _build_config(
        migrate=migrate,
        strict_fragments=strict_fragments,
        strict_overrides=strict_overrides,
        quiet=quiet,
        validate_profile=validate_profile,
        _override_snapshot=_override_snapshot,
    )
    _config_module.check_relative_config_paths(cfg)
    return cfg


def rebase_embedding(identity: EmbeddingConfig, pins: EmbeddingConfig) -> EmbeddingConfig:
    """Rebuild an embedding section on *identity*, keeping *pins*' editable fields.

    Non-mutable inputs (provider, model, variant, …) come from *identity*; only
    the explicitly set ``MUTABLE_FIELDS["embedding"]`` values come from *pins*.
    Revalidating from explicit inputs regenerates identity-derived defaults
    (E5's ``onnx_batch_size``) instead of carrying another identity's.
    """
    mutable = MUTABLE_FIELDS["embedding"]
    inputs = {
        key: value
        for key, value in identity.model_dump(exclude_unset=True).items()
        if key not in mutable
    }
    inputs.update(
        {key: value for key, value in pins.model_dump(exclude_unset=True).items() if key in mutable}
    )
    return EmbeddingConfig.model_validate(inputs)


def restamp_embedding(section: EmbeddingConfig, stored: Mapping[str, Any]) -> EmbeddingConfig:
    """Rebuild *section* on a stored embedding identity (revert-to-stored).

    The stored provider, model and dimension (and the token cap when the stamp
    records one) replace the section's; every other field the section holds
    explicitly (``model_fields_set``: config.json, config.d, env, or an earlier
    edit) is kept. Values the validator generated for the previous identity,
    such as E5's ``threads`` and ``onnx_batch_size``, are not inputs, so they
    are regenerated for the stored model instead of carried over (#2609).
    Raises ``ValidationError`` when the kept fields do not fit the stored
    identity (a quantized variant under a model without one).
    """
    inputs = section.model_dump(exclude_unset=True)
    inputs["provider"] = stored["provider"]
    inputs["model"] = stored["model"]
    inputs["dimension"] = stored["dimension"]
    if stored.get("max_sequence_tokens") is not None:
        inputs["max_sequence_tokens"] = stored["max_sequence_tokens"]
    return EmbeddingConfig.model_validate(inputs)


def _build_config(
    *,
    migrate: bool = False,
    strict_fragments: bool = False,
    strict_overrides: bool = False,
    quiet: bool = False,
    include_overrides: bool = True,
    validate_profile: bool = True,
    embedding_context: EmbeddingConfig | None = None,
    _override_snapshot: _ConfigFileSnapshot | None = None,
    _fragment_snapshots: tuple[_ConfigFileSnapshot, ...] | None = None,
    _environ: Mapping[str, str] | None = None,
) -> Mem2MemConfig:
    """Shared layer replay, with normalization after the final profile selection.

    Comparands omit config.json but can retain the caller's selected model.
    Only non-mutable embedding inputs come from that context: copying its
    batch size would make a user pin compare equal to itself. Revalidate from
    explicit inputs so generated E5 defaults remain unpinned.

    ``_environ`` replays the layers under that environment in place of the
    process's, for the ``MEMTOMEM_*`` settings: the values the config starts
    from, and which file values a variable holds back. ``migrate`` writes
    ``config.json`` and may load the files again, so it cannot be combined with
    given inputs.
    """
    given = (_environ, _override_snapshot, _fragment_snapshots, embedding_context)
    if migrate and any(value is not None for value in given):
        raise ValueError("a build from given inputs cannot migrate config.json")
    # Writers supply the target file already read under its write lock.
    # This also avoids consulting the default file for an explicit config_path.
    override = None
    if include_overrides:
        override = (
            _override_snapshot
            if _override_snapshot is not None
            else _read_config_file(_override_path(), optional=True)
        )
    if override is not None and strict_overrides and override.exists:
        if override.error is not None:
            raise override.error
        if not isinstance(override.data, dict):
            raise ValueError(f"config overrides in {override.path} must be a JSON object")

    cfg = Mem2MemConfig() if _environ is None else Mem2MemConfig.from_environment(_environ)
    # A save shares these reads between identity resolution and its comparand.
    # An explicitly empty snapshot must not pick up newly created fragments.
    fragments = (
        _fragment_snapshots
        if _fragment_snapshots is not None
        else tuple(_read_config_fragments(_config_d_path()))
    )
    profile_context = _resolve_embedding_context(
        cfg, fragments, override, embedding_context, _environ
    )
    load_config_d(
        cfg,
        quiet=quiet,
        strict=strict_fragments,
        indexing_profile_context=profile_context,
        _snapshots=fragments,
        _environ=_environ,
    )
    if include_overrides:
        load_config_overrides(
            cfg,
            migrate=False,
            strict=strict_overrides,
            indexing_profile_context=profile_context,
            _snapshot=override,
            _environ=_environ,
        )
        if (
            migrate
            and override is not None
            and not _config_module._migrate_auto_discover_once(cfg, override)
        ):
            # config.json may have changed since it was read above, so *cfg* may
            # hold old values. Load what is there now; a later load migrates.
            return _build_config(
                strict_fragments=strict_fragments,
                strict_overrides=strict_overrides,
                quiet=quiet,
                validate_profile=validate_profile,
            )
    if embedding_context is not None:
        cfg.embedding = rebase_embedding(embedding_context, cfg.embedding)
    from memtomem.embedding.profiles import apply_e5_defaults, fill_e5_defaults

    if include_overrides and validate_profile:
        apply_e5_defaults(cfg)
    else:
        # Omitted overrides may be what makes the runtime config valid;
        # diagnostic views also need to display invalid file settings.
        # These values are inspection/comparison inputs, not a runnable stack.
        fill_e5_defaults(cfg)
    return cfg


def _resolve_embedding_context(
    seed: Mem2MemConfig,
    fragments: tuple[_ConfigFileSnapshot, ...],
    override: _ConfigFileSnapshot | None,
    embedding_context: EmbeddingConfig | None,
    environ: Mapping[str, str] | None = None,
) -> EmbeddingConfig:
    """Resolve only embedding from an untouched seed and the captured inputs.

    The data applicators share all field/section rules with the real loaders,
    but this projection never emits diagnostics, logs, or migration writes.
    A rejected section keeps its preceding baseline; replaying from partially
    loaded state could instead resurrect it. Strict failures are reported by
    the real load, in its usual order.
    """
    projection = seed.model_copy(deep=True)
    # A deprecated field warns when its section is validated. Only the real load
    # should surface that.
    with warnings.catch_warnings(record=True):
        warnings.simplefilter("always")
        _apply_config_fragments(
            projection,
            (fragment.embedding_only() for fragment in fragments),
            report=False,
            environ=environ,
        )
        if override is not None:
            _apply_override_snapshot(
                projection, override.embedding_only(), report=False, environ=environ
            )
    if embedding_context is not None:
        return rebase_embedding(embedding_context, projection.embedding)
    return projection.embedding
