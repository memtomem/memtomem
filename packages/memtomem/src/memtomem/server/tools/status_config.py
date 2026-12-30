"""Tools: mem_stats, mem_status, mem_config, mem_embedding_reset, mem_version."""

from __future__ import annotations

import asyncio
import copy
import json
import importlib.util
from importlib.metadata import PackageNotFoundError, version as distribution_version
import logging
import os
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import BaseModel

from memtomem import __version__
from memtomem._runtime_paths import scrub_text
from memtomem.constants import NON_SYSTEM_NAMESPACES
from memtomem._instance_registry import (
    enumerate_live_instances as _enumerate_live_instances,
    store_digest_for as _store_digest_for,
)
from memtomem.embedding.identity import (
    STALE_PROCESS_FIX,
    bind_embedding_identity,
    embedder_identity,
    embedding_mismatch_config_fix,
    embedding_reset_cost,
    embedding_reset_counts,
    store_has_nothing_to_reset,
)
from memtomem.embedding.runtime import publish_onnx_batch_size
from memtomem.decision_record import project_slug
from memtomem.errors import (
    ProjectContextUnresolved,
    ProjectDirUnavailable,
    ProjectWorktreesUnreadable,
    TransactionOwnedError,
)
from memtomem.generation import ComponentGeneration
from memtomem.runtime.components import prune_settled_generations
from memtomem.runtime.project_context import (
    one_line_path,
    project_of_directory,
    resolve_directory_argument,
)
from memtomem.server import mcp
from memtomem.server.client_paths import client_cwd_of
from memtomem.server.context import CtxType, _get_app_initialized
from memtomem.server.background import track_task
from memtomem.server.error_handler import tool_handler
from memtomem.server.tool_registry import register
from memtomem.server.helpers import (
    _set_config_key,
    mcp_saved_fields,
)
from memtomem.secret_masking import mask_secrets
from memtomem.storage.fts_tokenizer import tokenizer_identity
from memtomem.storage.fts_tokenizer_record import compare_fts_tokenizers
from memtomem.storage.orphan_detect import RetainRule, orphan_candidate_sources, source_state

if TYPE_CHECKING:
    from memtomem.config import EmbeddingConfig, Mem2MemConfig, SaveReceipt, SearchConfig
    from memtomem.server.context import AppContext
    from memtomem.storage.sqlite_backend import SqliteBackend

logger = logging.getLogger(__name__)


def _fusion_settings(search: SearchConfig) -> dict[str, object]:
    """Configured two-leg RRF inputs, before request limits and score modifiers."""
    return {
        "rrf_k": search.rrf_k,
        "rrf_weights": list(search.rrf_weights),
        "bm25_candidates": search.bm25_candidates,
        "dense_candidates": search.dense_candidates,
    }


def _dependency_state(module: str, distribution: str | None = None) -> dict[str, object]:
    """Return a secret-free, non-importing dependency availability report."""
    try:
        available = importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        # Test doubles and partially initialized imports may have no __spec__.
        available = False
    installed_version: str | None = None
    if available:
        try:
            installed_version = distribution_version(distribution or module)
        except PackageNotFoundError:
            pass
    return {"available": available, "version": installed_version}


def collect_runtime_profile() -> dict[str, object]:
    """Snapshot resolved configuration/dependencies without initializing models or storage."""
    try:
        from memtomem.config import Mem2MemConfig, load_config_d, load_config_overrides

        config = Mem2MemConfig()
        load_config_d(config, quiet=True)
        load_config_overrides(config, migrate=False)
    except Exception:
        logger.debug("Unable to collect runtime profile", exc_info=True)
        return {"schema_version": 1, "config_state": "error"}

    fastembed = _dependency_state("fastembed")
    kiwi = _dependency_state("kiwipiepy")
    provider = str(config.embedding.provider)
    dense_configured = bool(config.search.enable_dense and provider != "none")
    dense_available = dense_configured and not (
        provider == "onnx" and not bool(fastembed["available"])
    )
    bm25_available = bool(config.search.enable_bm25)

    def retrieval_mode(*, dense: bool) -> str:
        if bm25_available and dense:
            return "hybrid"
        if bm25_available:
            return "bm25_only"
        if dense:
            return "dense_only"
        return "disabled"

    configured_mode = retrieval_mode(dense=dense_configured)
    effective_mode = retrieval_mode(dense=dense_available)

    missing_extras: list[str] = []
    fastembed_required_for: list[str] = []
    if provider == "onnx":
        fastembed_required_for.append("embedding")
    if config.rerank.enabled and config.rerank.provider == "fastembed":
        fastembed_required_for.append("rerank")
    if fastembed_required_for and not fastembed["available"]:
        missing_extras.append("onnx")
    if config.search.tokenizer == "kiwipiepy" and not kiwi["available"]:
        missing_extras.append("korean")

    fastembed["required_for"] = fastembed_required_for
    kiwi["required_for"] = ["tokenizer"] if config.search.tokenizer == "kiwipiepy" else []
    return {
        "schema_version": 1,
        "config_state": "ok",
        "embedding": {
            "provider": provider,
            "model": str(config.embedding.model),
            "dimension": int(config.embedding.dimension),
        },
        "search": {
            **_fusion_settings(config.search),
            "enable_bm25": bool(config.search.enable_bm25),
            "enable_dense": bool(config.search.enable_dense),
            "tokenizer": str(config.search.tokenizer),
            "configured_mode": configured_mode,
            "effective_mode": effective_mode,
        },
        "rerank": {
            "enabled": bool(config.rerank.enabled),
            "provider": str(config.rerank.provider),
        },
        "dependencies": {"fastembed": fastembed, "kiwipiepy": kiwi},
        "missing_extras": missing_extras,
    }


@mcp.tool()
@tool_handler
async def mem_stats(
    ctx: CtxType = None,
) -> str:
    """Return current memory index statistics: total chunks, sources, and storage backend.

    Use this to quickly assess how many memories are indexed before searching.
    """
    app = await _get_app_initialized(ctx)
    data = await app.storage.get_stats()
    total_chunks = data.get("total_chunks", 0)
    total_sources = data.get("total_sources", 0)
    backend = app.config.storage.backend

    out = (
        f"Memory index statistics:\n"
        f"- Stored chunks: {total_chunks} (held and pending sources included)\n"
        f"- Stored sources: {total_sources}\n"
        f"- Storage backend: {backend}"
    )

    # Surface live degraded-mode state so monitoring probes and the Web UI
    # can detect it without a second tool call. Reads from
    # ``storage.embedding_mismatch`` (not the startup-time
    # ``ctx.embedding_broken`` snapshot) so the line disappears as soon as
    # ``mem_embedding_reset`` clears the mismatch. See ``mem_status`` for
    # the full structured warning block.
    mismatch = getattr(app.storage, "embedding_mismatch", None)
    if mismatch is not None:
        stored = mismatch["stored"]
        cfg = mismatch["configured"]
        config_fix = embedding_mismatch_config_fix(mismatch)
        fix = (
            f"To repair, {config_fix}."
            if config_fix
            else 'Run mem_embedding_reset(mode="apply_current") to repair.'
        )
        out += (
            "\n- Embedding: DEGRADED — "
            f"stored {scrub_text(str(stored['provider']))}/{scrub_text(str(stored['model']))} "
            f"({stored['dimension']}d) "
            f"vs configured {scrub_text(str(cfg['provider']))}/{scrub_text(str(cfg['model']))} "
            f"({cfg['dimension']}d). "
            f"{fix}"
        )

    return out


def _web_ui_identity() -> tuple[int, str] | None:
    """Return the running Web UI's registry ``(pid, procid)``, or ``None``.

    Any probe failure answers ``None``, which leaves the Web UI counted — the
    behaviour before it registered, never a hidden server.
    """
    try:
        from memtomem.cli._liveness import check_web_liveness
        from memtomem.cli.web import verified_web_identity

        return verified_web_identity(check_web_liveness())
    except Exception:
        logger.debug("web UI identity probe failed", exc_info=True)
        return None


def _watcher_unavailable_fix() -> str:
    """How to move this server off the failing watcher backend (#3080).

    Names the environment variables that set the backend when there are any:
    either shape outranks ``config.json``, so advising a file edit over one
    would change nothing. Names only, never values.
    """
    from memtomem.config import env_bindings_for

    tail = "or close other memtomem-server sessions, then restart the server."
    bindings = env_bindings_for("indexing", "watcher_backend")
    if not bindings:
        return (
            f'Set "indexing": {{"watcher_backend": "polling"}} in ~/.memtomem/config.json, {tail}'
        )
    names = " and ".join(
        f'{b.name} (its "watcher_backend" key)' if b.whole_section else b.name for b in bindings
    )
    return (
        f"The environment sets the watcher backend through {names}, which overrides "
        f'~/.memtomem/config.json: set it to "polling" there, {tail}'
    )


def _collect_concurrent_writers(db_path: Path) -> dict | None:
    """Build the ``concurrent_server_writers`` warning, or ``None``.

    Runs in a worker thread (registry probing takes a bounded
    cross-process lock). Live registrations are grouped by ``procid`` —
    the per-process random identity — because pid values can collide
    across pid namespaces while two flagged contexts in one process must
    still count as one server. The kind is deliberately cause-neutral:
    two live servers on one store is *also* the documented-legitimate
    multi-editor-session state ("One server at a time" in
    ``docs/guides/mcp-clients.md``), so the wording names both readings
    and the machine fields carry observations only. Values are scalar
    strings (the generic warning renderer requires it) and contain pids
    only — no paths, no digests.
    """
    digest = _store_digest_for(db_path)
    if digest is None:
        return None
    result = _enumerate_live_instances(digest)
    if not result.complete:
        return None
    groups: dict[str, object] = {}
    for info in result.instances:
        groups.setdefault(info.procid, info)
    # ``mm web`` registers too (#2574), but this warning is about MCP client
    # registrations: a Web UI beside one server is the normal setup. Its group
    # is set aside only on a ``(pid, procid)`` match with ``web.json`` — a pid
    # alone could be a server in another pid namespace.
    web_pid: int | None = None
    web = _web_ui_identity()
    if web is not None and web[1] in groups and groups[web[1]].pid == web[0]:  # type: ignore[attr-defined]
        del groups[web[1]]
        web_pid = web[0]
    if len(groups) < 2:
        return None
    ordered = sorted(groups.values(), key=lambda i: (i.pid, i.procid))  # type: ignore[attr-defined]
    pids = ", ".join(str(i.pid) for i in ordered)  # type: ignore[attr-defined]
    detail = (
        f"{len(groups)} live memtomem-server processes (pids {pids}) have this "
        "store open. Expected when multiple editor sessions are open; with a "
        "single session it often means one client has two memtomem "
        "registrations (e.g. manual + plugin)."
    )
    if web_pid is not None:
        detail += f" The Web UI (pid {web_pid}) also has it open."

    warning: dict = {
        "kind": "concurrent_server_writers",
        "detail": detail,
        "fix": "If unintended, keep exactly one memtomem registration in your "
        "MCP client and restart it — see the coexistence guide.",
        "doc": "docs/guides/mcp-clients.md#one-server-at-a-time",
    }
    # Per-GROUP representatives, matching the grouping semantics above —
    # a second registration inside one process contributes no extra vote.
    ppids = {info.ppid for info in ordered}  # type: ignore[attr-defined]
    if len(ppids) == 1:
        # Observation, not a verdict: equal recorded parent pids suggest —
        # but do not prove — one client launched both (pid reuse and
        # namespaces exist). The cause hypothesis stays in prose above.
        warning["same_parent"] = "true"
        warning["detail"] = detail + " All entries recorded the same parent PID."
    return warning


def _tokenizer_warning(configured: str, storage: SqliteBackend) -> dict | None:
    """The tokenizer warning for a status report, judged on the backend's live tokenizer.

    *configured* is ``search.tokenizer`` as the report shows it; *storage* is
    the backend whose tokenizer (``fts_tokenizer``) and effective tokenizer
    (``fts_tokenizer_effective``) are read here. In ``mem_status`` that is the
    server's own backend; ``mm status`` builds its backend from its config, so
    the two agree there. When they differ, a ``search.tokenizer`` switch has
    not taken effect in this process (#3936): that is reported as
    ``tokenizer_switch_pending``, never as a fallback, because the
    install-Kiwi remedy would reverse a switch away from Kiwi. A Kiwi fallback
    on the live backend is reported inside it. When they agree, the fallback
    is judged as below.
    """
    live = storage.fts_tokenizer
    if live != configured:
        return _tokenizer_switch_pending_warning(configured, live, storage)
    return _tokenizer_fallback_warning(live, storage)


def _tokenizer_switch_pending_warning(configured: str, live: str, storage: SqliteBackend) -> dict:
    """``search.tokenizer`` names *configured* but the backend still runs *live* (#3936).

    It states the runtime drift only. What wrote the keyword index is a separate
    question, answered by ``keyword_index_tokenizer_mismatch`` beside this one
    (#3404). The ``fix`` names the target and what it needs, not a rebuild
    command — the retry belongs to the switch path (#3193).
    """
    active = storage.fts_tokenizer_effective
    backend = live if active == live else f"{live} (it tokenizes with {active})"
    detail = (
        f"search.tokenizer={configured} but this server's backend is still set to "
        f"{backend}: the switch to {configured} has not taken effect in this process."
    )
    if live == "kiwipiepy" and active != live:
        detail += (
            f" Its kiwipiepy tokenizer has fallen back to {active} here, so rows indexed "
            "meanwhile can be tokenized differently from the others and Korean keyword "
            "search can miss notes."
        )
    elif live == "kiwipiepy" and not _dependency_state("kiwipiepy")["available"]:
        detail += (
            " The kiwipiepy module cannot be found here, so if this backend is still set to "
            "kiwipiepy at its first keyword call, it will fall back to unicode61."
        )
    fix = f"apply search.tokenizer={configured} to this server again"
    if configured == "kiwipiepy":
        fix = (
            "install the korean extra in every process that uses this store (launch "
            "memtomem[onnx,korean] instead of memtomem[onnx]) and restart any process that "
            f"has already fallen back to unicode61, then {fix}"
        )
    return {
        "kind": "tokenizer_switch_pending",
        "configured": configured,
        "live": live,
        "active": active,
        "detail": detail,
        "fix": fix,
    }


def _tokenizer_fallback_warning(configured: str, storage: SqliteBackend) -> dict | None:
    """Warn while a ``kiwipiepy`` store is being tokenized as ``unicode61`` (#2647).

    Without ``kiwipiepy`` the store's backend tokenizes as ``unicode61`` from
    the first kiwipiepy call on and keeps writing, so one FTS index ends up holding two token
    representations and Korean BM25 queries miss rows across them. Two
    signals, either sufficient: the process already fell back (sticky — a
    later install does not undo it), or the module cannot be found (the
    fallback is pending; status never tokenizes, so it would not trip it).
    Neither imports Kiwi. Rows written during a fallback stay damaged after
    the extra is installed, so the fix ends with a rebuild. *storage* is the
    store's backend; only a kiwipiepy store reads its ``fts_tokenizer_effective``.
    """
    if configured != "kiwipiepy":
        return None
    active = storage.fts_tokenizer_effective
    installed = bool(_dependency_state("kiwipiepy")["available"])
    if active == "kiwipiepy" and installed:
        return None
    if active != "kiwipiepy":
        state = f"this process is tokenizing with {active}"
    else:
        state = "kiwipiepy is not installed here, so this process will fall back to unicode61"
    return {
        "kind": "tokenizer_fallback",
        "configured": configured,
        "active": active,
        "detail": f"search.tokenizer=kiwipiepy but {state}. Rows it indexes are "
        "tokenized differently from kiwipiepy rows, so Korean keyword search misses "
        "notes across the two.",
        # The rebuild goes through the server: it rebuilds the store that server
        # has open, with that server's tokenizer. A shell ``mm`` may lack the
        # extra (and rebuild as unicode61), be absent on a uvx-only install, or
        # open another store — a plugin launcher passes the server only some
        # environment variables, and a relative store path resolves against the
        # shell's working directory, not the server's. Any process still running
        # without the extra, or configured with another tokenizer, writes
        # unicode61 rows into the rebuilt index, so the restart is stated as a
        # rule; the writers named are examples, not a list. Only MCP servers can
        # be checked from here: the store records which tokenizers wrote to its
        # keyword index, not which processes did.
        # The status check comes before the rebuild: the rebuild's reply names
        # the tokenizer it used, but only after it has rewritten the whole index
        # with it. The check asks for the tokenizer as well as a clean warning:
        # a kiwipiepy setting made at runtime and never saved is gone after the
        # restart, which clears the warning too, and a rebuild from that state
        # would switch one server while the others keep writing unicode61.
        "fix": "install the korean extra wherever memtomem runs (launch "
        "memtomem[onnx,korean] instead of memtomem[onnx]). Let running indexing "
        "commands finish, then restart every process that uses this store, each with "
        "`search.tokenizer` set to kiwipiepy — MCP servers, `mm web`, `mm shell` and "
        "applications embedding memtomem, for example. Check `mem_status()` on each "
        "MCP server and continue only once it shows `search.tokenizer` as kiwipiepy "
        "and the same version after `Keyword search:` as every other server (`mm web` and "
        "applications need that version too), and "
        "neither this warning nor `tokenizer_switch_pending` is shown there (a "
        "kiwipiepy setting that was never saved is "
        "lost on restart, and the warning with it). Then rebuild the keyword index "
        "once, from one of those servers through an MCP client connected to it: "
        '`mem_do(action="config", params={"key": "search.tokenizer", "value": '
        '"kiwipiepy"})`; its reply should say `FTS index rebuilt with kiwipiepy`. '
        "`mm config set search.tokenizer kiwipiepy` does the same only where that "
        "`mm` has the korean extra, shows the same version in `mm status` and opens the "
        "same store (same config, environment and working directory), and where no "
        "environment variable sets the tokenizer",
    }


def _keyword_tokenizer_identity(storage: SqliteBackend) -> str:
    """What this process's keyword search tokenizes with, as the store records it.

    A kiwipiepy backend whose module cannot be found counts as ``unicode61``,
    which its first keyword call will make it.
    """
    active = storage.fts_tokenizer_effective
    if active == "kiwipiepy" and not _dependency_state("kiwipiepy")["available"]:
        return "unicode61"
    return tokenizer_identity(active)


def _keyword_index_tokenizer_warning(
    configured: str,
    storage: SqliteBackend,
    recorded: frozenset[str] | None,
    identity: str | None = None,
) -> dict | None:
    """What the store's record of its keyword index's writers calls for (#3404, #4602).

    Compared with what the backend tokenizes with, not with *configured*: while
    a switch is pending those differ, and keyword search follows the backend.
    A kiwipiepy store without a record is asked for one rebuild, since it can
    hold the words of another version. Not when this process cannot tell its own
    version. The ``fix`` names the guide and no command, because every process
    that uses the store has to agree before one of them rebuilds. *identity* is
    :func:`_keyword_tokenizer_identity` where the caller has already asked.
    """
    identity = identity or _keyword_tokenizer_identity(storage)
    state = compare_fts_tokenizers(recorded, identity)
    fix = (
        "give every process that uses this store the same tokenizer, and for kiwipiepy the same "
        "minor version, then rebuild the keyword index once, following the steps in the guide"
    )
    doc = "docs/guides/configuration.md#rebuild-the-keyword-index"
    if state == "unrecorded" and identity.startswith("kiwipiepy "):
        return {
            "kind": "keyword_index_tokenizer_unknown",
            "configured": configured,
            "active": storage.fts_tokenizer_effective,
            "detail": f"This process's keyword search tokenizes with {identity}, but the store "
            "does not say which version wrote its keyword index. Another minor version splits "
            "some Korean words differently, so keyword search can miss notes.",
            "fix": fix,
            "doc": doc,
        }
    if state != "mismatch" or recorded is None:
        return None
    names = sorted(recorded)
    return {
        "kind": "keyword_index_tokenizer_mismatch",
        "configured": configured,
        "active": storage.fts_tokenizer_effective,
        "recorded": names,
        "detail": f"This process's keyword search tokenizes with {identity}, but the "
        f"store's keyword index has been written with {' and '.join(names)} since it was last "
        "empty or rebuilt. Keyword search can miss notes written with another tokenizer.",
        "fix": fix,
        "doc": doc,
    }


# A store this large or larger is told when its keyword index has no prefix
# index. The saving grew with the store and showed no crossover in six
# sub-samples of one 48,519-chunk store: with 100 questions (median 14 words)
# the keyword statements of 10,000 chunks went from 119 to 51 ms at the median,
# and those of 1,000 chunks from 15 to 7 ms (#4428).
_PREFIX_INDEX_NOTICE_MIN_CHUNKS = 10_000


async def _prefix_index_warning(storage: object, total_chunks: int) -> dict | None:
    """The notice for a large store whose keyword index has no prefix index (#4428).

    *total_chunks* is every chunk row of the store. The ``fix`` names the
    guide and no command: its steps check the store and the tokenizer before
    the rebuild, which this report cannot do for another process.
    """
    if total_chunks < _PREFIX_INDEX_NOTICE_MIN_CHUNKS:
        return None
    probe = getattr(storage, "keyword_index_is_legacy", None)
    if probe is None or not await probe():
        return None
    return {
        "kind": "keyword_index_no_prefix_index",
        "chunks": total_chunks,
        "detail": "This store's keyword index has no prefix index. Search still works, "
        "but keyword matching can be slower, especially for long queries.",
        "fix": "rebuild the keyword index once, following the steps in the guide: "
        "before rebuilding, check the store and the intended tokenizer, and afterwards "
        "the tokenizer the rebuild reports. The rebuild holds the store's write lock "
        "while it runs",
        "doc": "docs/guides/configuration.md#prefix-index-of-the-keyword-table",
    }


def _shared_daemon_runtime(app: AppContext) -> dict[str, object]:
    """``{"shared_daemon": {...}}`` inside a shared daemon (#3381), else ``{}``.

    A standalone server has no daemon, and the key is then absent, not null.
    A standalone server that a ``--shared NAME`` session fell back to carries
    ``{"shared_fallback": {"name", "reason"}}`` instead. ``dependencies_differ``
    is about the session of *app*, and present only when true.
    """
    from memtomem.server.context import shared_daemon_summary, shared_fallback

    summary = shared_daemon_summary()
    if summary is not None:
        if app.dependencies_differ:
            summary = {**summary, "dependencies_differ": True}
        return {"shared_daemon": summary}
    fallback = shared_fallback()
    return {"shared_fallback": fallback} if fallback is not None else {}


async def collect_status_report(app: AppContext) -> dict:
    """Gather the status report as a structured dict.

    Single source of truth for both surfaces: ``mm status --format json``
    emits this dict verbatim, and ``render_status_report`` turns it into
    the human-readable text ``mem_status`` / ``mm status`` print. Keys are
    part of the CLI's machine-readable contract — treat renames as
    breaking. ``warnings`` entries keep the stable ``kind``/``fix``
    (plus optional ``doc``/``detail``) schema documented on
    ``mem_status``.
    """
    stats = await app.storage.get_stats()
    config = app.config
    try:
        client_cwd = client_cwd_of(app)
        cwd = (client_cwd if client_cwd is not None else Path(os.getcwd())).resolve()
    except (OSError, RuntimeError):
        # ``RuntimeError``: Python 3.12 for a cwd that runs through a symlink
        # loop, naming the path; the report shows the cwd as unavailable (#3987).
        cwd = None
    from memtomem.server.tools.search import (
        _resolve_project_context_from_dirs,
        _resolve_project_context_root,
    )

    from memtomem.errors import ProjectDirUnavailable

    # A looping registered directory makes the lookup refuse (#3987); the
    # report says so instead of failing, and claims no project context.
    project_context_unavailable = False
    try:
        project_root = _resolve_project_context_root(app)
    except ProjectDirUnavailable:
        project_root = None
        project_context_unavailable = True
    bound_root = getattr(app, "bound_project_root", None)
    # Containment gives a root the cwd is in. One it is not in was reached
    # through a linked git worktree of that project's main checkout (#3948).
    through_worktree = (
        project_root is not None
        and bound_root is None
        and cwd is not None
        and not cwd.is_relative_to(project_root)
    )

    stored = getattr(app.storage, "stored_embedding_info", None)
    if stored:
        embedding = {
            "provider": stored["provider"],
            "model": stored["model"],
            "dimension": stored["dimension"],
            "source": "stored",
        }
    else:
        embedding = {
            "provider": config.embedding.provider,
            "model": config.embedding.model,
            "dimension": config.embedding.dimension,
            "source": "configured",
        }

    # Resolved off the event loop: a stalled mount must not stall the report.
    # An entry that cannot be resolved (a symlink loop) is shown as written.
    def _display(p: Path) -> str:
        try:
            return str(Path(p).expanduser().resolve())
        except (OSError, RuntimeError):
            return str(p)

    retain_dirs = await asyncio.to_thread(
        lambda: [_display(p) for p in config.indexing.retain_missing_dirs]
    )

    # Orphan check — count source files no longer on disk
    orphaned = 0
    archived = 0
    held_sources = 0
    pending_sources = 0
    source_files: set[Path] = set()
    hidden_paths: set[Path] = set()
    try:
        source_files = await orphan_candidate_sources(app.storage)
    except Exception:
        logger.debug("Orphan detection failed", exc_info=True)
    try:
        if hasattr(type(app.storage), "get_held_sources"):
            held = set(await app.storage.get_held_sources())
            held_sources = len(held)
            hidden_paths.update(held)
        if hasattr(type(app.storage), "get_pending_source_checks"):
            pending = set(await app.storage.get_pending_source_checks())
            pending_sources = len(pending)
            hidden_paths.update(pending)
    except Exception:
        logger.debug("Held-source status query failed", exc_info=True)
    try:
        missing = [sf for sf in source_files - hidden_paths if not sf.exists()]

        # Missing sources under ``retain_missing_dirs`` are archives the user
        # chose to keep, not orphans to clean up (#2833).
        # ``exists()`` is also False for errors such as a symlink loop; only a
        # confirmed absence makes a retained source an archive.
        def _count_archived() -> int:
            rule = RetainRule.prepare(config.indexing)
            return sum(
                1 for sf in missing if rule.retains_key(str(sf)) and source_state(sf) == "missing"
            )

        archived = await asyncio.to_thread(_count_archived)
        orphaned = len(missing) - archived
    except Exception:
        logger.debug("Unheld orphan count failed", exc_info=True)

    # Dense-vector coverage. The ``none`` state surfaces the BM25-only
    # run case loudly: an embedder that crashed mid-init or fell back to
    # NoopEmbedder will still index chunks into ``chunks`` +
    # ``chunks_fts`` but skip ``chunks_vec`` entirely, so semantic search
    # returns nothing while keyword search keeps working. The check is
    # gated on ``hasattr`` so older storage doubles that haven't grown
    # the method don't break the report; ``None`` means "unknown", not
    # "no coverage".
    dense_coverage = None
    if hasattr(app.storage, "get_dense_coverage"):
        try:
            cov = await app.storage.get_dense_coverage()
            total = int(cov["total"])
            with_dense = int(cov["with_dense"])
            if total > 0:
                if with_dense == total:
                    state = "full"
                elif with_dense == 0:
                    state = "none"
                else:
                    state = "partial"
                dense_coverage = {
                    "with_dense": with_dense,
                    "total": total,
                    "percent": round((with_dense / total) * 100, 1),
                    "state": state,
                }
            else:
                dense_coverage = {
                    "with_dense": with_dense,
                    "total": total,
                    "percent": None,
                    "state": "empty",
                }
        except Exception:
            logger.debug("dense coverage query failed", exc_info=True)

    from memtomem.storage.sqlite_helpers import (
        open_storage_db_path,
        open_storage_identity_path,
        resolve_path,
    )

    db_path_resolved = open_storage_db_path(app.storage, config.storage.sqlite_path)
    identity_path = open_storage_identity_path(app.storage, config.storage.sqlite_path)

    warnings: list[dict] = []
    # Sections the config loaders read and rejected (#2385 item 3). A stale
    # key can cost the whole section — the embedding one takes the server to
    # ``provider="none"`` — and used to be a log line nothing surfaced.
    warnings.extend(
        diagnostic.as_status_warning() for diagnostic in getattr(config, "load_diagnostics", ())
    )
    # A binding is not re-checked per call (see ``mem_project_bind``), so this
    # report is where an unregistration that has not reached it yet shows.
    if bound_root is not None:
        try:
            rechecked = _resolve_project_context_from_dirs(
                config.indexing.project_memory_dirs, anchor=bound_root
            )
        except ProjectDirUnavailable:
            # Whether the bound root is still registered cannot be told; the
            # binding itself still holds, so it is not reported unregistered.
            rechecked = bound_root
            project_context_unavailable = True
        if rechecked != bound_root:
            warnings.append(
                {
                    "kind": "bound_project_unregistered",
                    "detail": f"bound project root {bound_root} has no registered project tier",
                    "fix": "restart the server, or re-register with mm mem init in that project",
                }
            )
    if project_context_unavailable:
        warnings.append(
            {
                "kind": "project_dir_unavailable",
                "detail": (
                    "an indexing.project_memory_dirs entry is a symbolic link loop, so "
                    "project scope cannot be judged against the registered directories: "
                    "project-context lookups and project-tier registration checks refuse "
                    "until it is repaired (a bound project root is kept)"
                ),
                "fix": "repair the link, or remove the entry from indexing.project_memory_dirs",
            }
        )
    if config.scheduler.enabled and not config.health_watchdog.enabled:
        warnings.append(
            {
                "kind": "scheduler_watchdog_disabled",
                "detail": "scheduler.enabled=True but health_watchdog.enabled=False",
                "fix": "set health_watchdog.enabled=True (scheduler rides its tick)",
            }
        )
    mismatch = getattr(app.storage, "embedding_mismatch", None)
    if mismatch is not None:
        warning_kind = (
            "embedding_policy_mismatch"
            if mismatch.get("policy_mismatch")
            and not mismatch.get("dimension_mismatch")
            and not mismatch.get("model_mismatch")
            else "embedding_dim_mismatch"
        )
        # #2424: say what the reset costs. ``vectors`` is the raw
        # ``chunks_vec`` row count — what ``reset_embedding_meta`` drops,
        # orphans included — not ``dense_coverage["with_dense"]``.
        vectors: int | None = None
        if hasattr(app.storage, "get_vector_count"):
            try:
                vectors = await app.storage.get_vector_count()
            except Exception:
                logger.debug("vector count query failed", exc_info=True)
        chunks = stats["total_chunks"]
        detail = embedding_reset_cost(chunks, vectors)
        warnings.append(
            {
                "kind": warning_kind,
                "stored": dict(mismatch["stored"]),
                "configured": dict(mismatch["configured"]),
                "chunks": chunks,
                "vectors": vectors,
                "detail": detail,
                "fix": embedding_mismatch_config_fix(mismatch)
                or "uv run mm embedding-reset --mode apply-current",
                "doc": "docs/guides/configuration.md#reset-flow",
            }
        )
    # Awaited before the backend's tokenizer is looked at, so no switch on this
    # event loop lands between the two warnings below. An advisory: a failed read reports nothing.
    recorded_tokenizers = None
    try:
        recorded_tokenizers = await app.storage.keyword_index_tokenizers()
    except Exception:
        logger.debug("keyword index tokenizer read failed", exc_info=True)
    # Read once: the report shows this value below, after awaits a config
    # edit could land in, and the warning must describe the same setting.
    configured_tokenizer = config.search.tokenizer
    tokenizer_warning = _tokenizer_warning(configured_tokenizer, app.storage)
    keyword_tokenizer = _keyword_tokenizer_identity(app.storage)
    if tokenizer_warning is not None:
        warnings.append(tokenizer_warning)
    # Not beside a fallback, whose fix already covers every process and ends in
    # a rebuild. Beside a pending switch it is shown: that fix is about this
    # server only.
    index_warning = None
    if tokenizer_warning is None or tokenizer_warning["kind"] == "tokenizer_switch_pending":
        index_warning = _keyword_index_tokenizer_warning(
            configured_tokenizer, app.storage, recorded_tokenizers, keyword_tokenizer
        )
    if (
        tokenizer_warning is not None
        and index_warning is not None
        and index_warning["kind"] == "keyword_index_tokenizer_unknown"
    ):
        # The switch decides first which tokenizer the store should have.
        index_warning = None
    if index_warning is not None:
        warnings.append(index_warning)
    if tokenizer_warning is None and index_warning is None:
        # Not beside a tokenizer warning: all of those remedies end in a
        # rebuild of the keyword index, and every rebuild creates the table
        # with the prefix index. A store still without it shows this in the
        # next report. An advisory, so a failed read reports nothing.
        try:
            prefix_warning = await _prefix_index_warning(app.storage, stats["total_chunks"])
            if prefix_warning is not None:
                warnings.append(prefix_warning)
        except Exception:
            logger.debug("keyword index probe failed", exc_info=True)
    # #1619: an explicitly enabled MMR silently does nothing without dense
    # retrieval (no vectors to diversify over) — surface the mismatch where
    # BM25-only operators will see it. MMR defaults to disabled, so this
    # never fires out of the box.
    if config.mmr.enabled and not config.search.enable_dense:
        warnings.append(
            {
                "kind": "mmr_disabled_no_dense",
                "detail": "mmr.enabled=True but search.enable_dense=False — diversity "
                "re-ranking is skipped",
                "fix": "set search.enable_dense=True (needs an embedding provider) "
                "or set mmr.enabled=False",
            }
        )

    # Entity-match boost ranks on ``chunk_entities`` rows. The indexer writes
    # those for every chunk it stores (#2145), so an empty table means a store
    # last indexed before that landed, or one indexed with
    # ``indexing.extract_entities`` off — either way an enabled boost over it is
    # inert rather than broken, and silently so. Same shape as the MMR advisory
    # above.
    if config.entity_boost.enabled and hasattr(app.storage, "get_entity_type_counts"):
        if not await app.storage.get_entity_type_counts():
            warnings.append(
                {
                    "kind": "entity_boost_no_entities",
                    "detail": "entity_boost.enabled=True but no entities have been "
                    "extracted — the boost is inert until this store is indexed "
                    "by a build that extracts entities, or a scan runs",
                    # ``mm index <path>`` alone will not do it: a file whose
                    # content is unchanged bucket as ``unchanged``, never
                    # ``to_upsert``, so no chunk is rewritten and no entity is
                    # extracted. ``--force`` is what re-writes them.
                    "fix": 'run mem_do(action="entity_scan") to populate entities (with '
                    "an LLM provider configured it must be reachable: a chunk whose LLM "
                    "call fails is left as it is; with llm.enabled=false the scan uses "
                    "the regex extractor), or re-index with mm index --force "
                    "<path> (with indexing.extract_entities on, the default)",
                }
            )

    # #3080: the server runs, but its file watcher has no observer. Read off
    # the watcher instance, which a ``from_runtime_owner`` facade shares with
    # its owner; a context that runs no watcher (``mm status``) has none.
    watcher = getattr(app, "_watcher", None)
    observer_error = getattr(watcher, "observer_error", None)
    if isinstance(observer_error, str):
        warnings.append(
            {
                "kind": "watcher_unavailable",
                "detail": f"The file watcher could not start ({observer_error}): file "
                "edits are not picked up live; source checks keep running.",
                "fix": _watcher_unavailable_fix(),
            }
        )

    # #1935: two live memtomem-server processes with this store open. The
    # registry probe is filesystem work behind a bounded cross-process
    # lock, so it runs off the event loop; any failure or incomplete pass
    # yields no warning (fail-open — this is an advisory, never a guess).
    if identity_path is not None:
        try:
            concurrent = await asyncio.to_thread(_collect_concurrent_writers, identity_path)
            if concurrent is not None:
                warnings.append(concurrent)
        except Exception:
            logger.debug("concurrent-writer detection failed", exc_info=True)

    from memtomem.indexing.watcher import effective_watcher_backend

    return {
        "inference": _inference_status(config),
        "config": {
            "storage_backend": config.storage.backend,
            "db_path": str(db_path_resolved),
            "embedding": embedding,
            "top_k": config.search.default_top_k,
            **_fusion_settings(config.search),
            "memory_dirs": [
                str(resolve_path(Path(p).expanduser())) for p in config.indexing.memory_dirs
            ],
            "project_memory_dirs": [
                str(resolve_path(Path(p).expanduser())) for p in config.indexing.project_memory_dirs
            ],
            "read_only_memory_dirs": [
                str(resolve_path(Path(p).expanduser()))
                for p in config.indexing.read_only_memory_dirs
            ],
            "retain_missing_dirs": retain_dirs,
            "watcher_backend": effective_watcher_backend(config.indexing),
        },
        "runtime": {
            "cwd": str(cwd) if cwd is not None else None,
            "project_context_root": str(project_root) if project_root is not None else None,
            "project_context_source": (
                "bound"
                if bound_root is not None
                else "unavailable"
                if project_context_unavailable
                else "linked_worktree"
                if through_worktree
                else "cwd"
            ),
            "keyword_tokenizer": keyword_tokenizer,
            **_shared_daemon_runtime(app),
        },
        "index": {
            "total_chunks": stats["total_chunks"],
            "total_sources": stats["total_sources"],
            "orphaned_sources": orphaned,
            "archived_sources": archived,
            "held_sources": held_sources,
            "pending_source_checks": pending_sources,
            "dense_coverage": dense_coverage,
        },
        # Immutable fields — these cannot be changed via mem_config at
        # runtime. Keys are the dotted names ``mm config set`` takes, so
        # operators are not surprised when a set on one of these paths
        # fails silently.
        "immutable": {
            "embedding.provider": config.embedding.provider,
            "embedding.model": config.embedding.model or None,
            "embedding.dimension": config.embedding.dimension,
            "search.tokenizer": configured_tokenizer,
            "storage.backend": config.storage.backend,
        },
        "warnings": warnings,
    }


def _inference_status(config: Mem2MemConfig) -> dict:
    """LLM / reranker providers and the configured remote inference endpoints."""
    from memtomem.inference_endpoints import remote_endpoints

    return {
        "llm": {"enabled": config.llm.enabled, "provider": config.llm.provider},
        "rerank": {"enabled": config.rerank.enabled, "provider": config.rerank.provider},
        "remote_endpoints": [
            {
                "component": ep.component,
                "provider": ep.provider,
                "host": ep.host,
                "sends": ep.sends,
            }
            for ep in remote_endpoints(config.embedding, config.llm, config.rerank)
        ],
    }


def _inference_status_lines(inference: dict) -> list[StatusLine]:
    """``LLM`` / ``Reranker`` rows and the ``Remote inference endpoints`` block."""
    from memtomem.inference_endpoints import NOT_COVERED

    def provider(section: dict) -> str:
        return section["provider"] if section["enabled"] else "off"

    lines = [
        StatusLine("kv", key="LLM:".ljust(11), value=provider(inference["llm"])),
        StatusLine("kv", key="Reranker:".ljust(11), value=provider(inference["rerank"])),
        StatusLine("blank"),
        StatusLine("section", value="Remote inference endpoints", meta={"tone": "plain"}),
        StatusLine("rule", value="--------------------------", meta={"tone": "plain"}),
    ]
    endpoints = inference["remote_endpoints"]
    if not endpoints:
        lines.append(StatusLine("source_item", value="  none configured"))
    for ep in endpoints:
        lines.append(
            StatusLine(
                "source_item",
                value=(
                    f"  - {ep['component']} ({ep['provider']}) -> {ep['host']}: sends {ep['sends']}"
                ),
            )
        )
    lines.append(StatusLine("source_hint", value=f"  {NOT_COVERED}"))
    return lines


# Dense-coverage hints, keyed by ``dense_coverage["state"]``.
_DENSE_HINTS = {
    "none": "  (BM25-only — dense retrieval will return nothing)",
    "partial": "  (partial dense coverage — some chunks BM25-only)",
}

_IMMUTABLE_GUIDANCE = (
    "  -> To change: re-run `mm init` for provider/tokenizer/backend, "
    "or `mm embedding-reset` to switch embedder (re-index required)."
)

_MAX_STATUS_SOURCE_ROWS = 8
_PROVIDER_SOURCE_LABELS = {
    "claude-memory": "Claude project memories",
    "claude-plans": "Claude plans",
    "codex": "Codex memories",
}


@dataclass(frozen=True)
class StatusLine:
    """One rendered report line, split so stylers never re-parse text.

    ``key`` carries its column padding (and the ``"- "``/``"  "`` warning
    prefix) so ``key + value + suffix`` reproduces the plain line exactly;
    ``role``/``meta`` tell the CLI styler what the line is without the
    regex re-parsing this replaced (#1615).
    """

    role: str  # "title" | "rule" | "section" | "kv" | "immutable_kv"
    # | "dense" | "guidance" | "source_item" | "source_hint"
    # | "warning_kv" | "blank"
    key: str = ""
    value: str = ""
    suffix: str = ""
    meta: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Neutralise control characters in the three rendered parts (#2410).

        Report rows carry values from outside the code — a ``config.d``
        fragment name and a pydantic message in the ``config_section_rejected``
        warning, provider/model names off the store and the config, resolved
        ``memory_dirs`` paths. A newline in any of them printed as an extra
        line that reads like a report row of its own (breaking the ``ljust``
        columns from there down), and an ANSI escape reached the terminal
        intact — status output gets pasted into issues and chat, so a forged
        ``- kind: …`` row inside it is believable.

        Here rather than at each call site because both renderers read these
        parts, not just the joined text: ``render_status_report`` joins
        ``text`` while the CLI styler colours ``key``/``value``/``suffix``
        separately, and a per-site call would fix the rows it remembered and
        leave the next one to re-learn this. The escaping is a no-op for
        everything the code composes itself: on a report carrying an
        embedding-mismatch warning it changes none of the 43 lines. Column
        padding is applied by the callers before construction, on keys this
        module writes, so escaping a value never shifts a column. ``meta``
        is deliberately not scrubbed: it selects styles, and nothing in it
        is displayed.

        The structured surface is untouched: ``mm status --json`` renders
        ``collect_status_report``'s dict, which keeps the real bytes — and it
        is the route to an exact value, because this escaping is not
        reversible. A literal backslash passes through, so ``\x0a`` in a
        rendered path is ambiguous between an escaped newline and a path that
        contains those four characters; two different paths can render as one
        line. That is a property of the human report rather than a new one
        — ``_shorten_status_path`` already contracts ``$HOME`` and the source
        lists already group and truncate — so read this text to diagnose, and
        ``--json`` to identify.
        """
        for part in ("key", "value", "suffix"):
            raw = getattr(self, part)
            scrubbed = scrub_text(raw)
            if scrubbed != raw:
                object.__setattr__(self, part, scrubbed)

    @property
    def text(self) -> str:
        return self.key + self.value + self.suffix


def _looks_windows_shaped(text: str) -> bool:
    """Return whether *text* is shaped like a Windows path (drive letter or UNC).

    The drive check requires an ASCII letter before the colon: ``:`` is legal
    inside a POSIX path, so a bare ``text[1] == ":"`` test would classify
    ``/:foo/bar`` as Windows-shaped and case-fold it.
    """
    drive_letter = len(text) >= 2 and text[1] == ":" and text[0].isascii() and text[0].isalpha()
    return drive_letter or text.startswith(("//", "\\\\"))


def _normalize_status_path(text: str, *, windows_style: bool) -> str:
    """Fold a path to one slash style for comparison.

    ``\\`` is only a separator on Windows-shaped paths; on POSIX it is a legal
    filename character, so folding it there would rewrite a real directory into
    a different, non-existent one in the human report.
    """
    normalized = text.replace("\\", "/") if windows_style else text
    return normalized.rstrip("/")


def _shorten_status_path(path: str, *, home: str | Path | None = None) -> str:
    """Contract a path below the user's home for deterministic human output.

    ``collect_status_report`` deliberately keeps resolved absolute paths for
    the JSON contract.  This helper is presentation-only and handles either
    slash style so a Windows-shaped fixture behaves the same on POSIX CI.
    Slash style is decided by the *home* shape, so a POSIX directory whose
    name contains a backslash stays verbatim.
    """
    home_text = str(Path.home().resolve() if home is None else home)
    windows_style = _looks_windows_shaped(home_text)
    normalized_path = _normalize_status_path(path, windows_style=windows_style)
    normalized_home = _normalize_status_path(home_text, windows_style=windows_style)
    if not normalized_home:
        return path

    compared_path = normalized_path.casefold() if windows_style else normalized_path
    compared_home = normalized_home.casefold() if windows_style else normalized_home
    if compared_path != compared_home and not compared_path.startswith(compared_home + "/"):
        return path

    relative = normalized_path[len(normalized_home) :].lstrip("/")
    if not relative:
        return "~"
    separator = "\\" if windows_style and "\\" in path and "/" not in path else "/"
    return f"~{separator}{relative.replace('/', separator)}"


def _status_source_entries(
    paths: list[str],
    *,
    group_providers: bool,
    keep_first: bool = False,
) -> list[tuple[str, int]]:
    """Return stable display rows paired with the source count each represents."""
    if not group_providers:
        return [(_shorten_status_path(path), 1) for path in paths]

    from memtomem.config import categorize_memory_dir

    entries: list[tuple[str, int]] = []
    tail = paths
    if keep_first and paths:
        # ``memory_dirs[0]`` is the user-tier write destination, so keep it
        # explicit instead of collapsing it into a provider summary (#3531).
        entries.append((_shorten_status_path(paths[0]), 1))
        tail = paths[1:]

    categories = [categorize_memory_dir(path) for path in tail]
    category_counts: dict[str, int] = {}
    for category in categories:
        category_counts[category] = category_counts.get(category, 0) + 1

    emitted_categories: set[str] = set()
    for path, category in zip(tail, categories, strict=True):
        count = category_counts[category]
        if category != "user" and count > 1:
            if category in emitted_categories:
                continue
            emitted_categories.add(category)
            label = _PROVIDER_SOURCE_LABELS.get(category, category.replace("-", " ").title())
            entries.append((f"{label} ({count} dirs)", count))
            continue
        entries.append((_shorten_status_path(path), 1))
    return entries


def _status_source_project_root(path: str) -> str | None:
    """Derive the project root from a registered project-tier source path.

    Mirrors ``_resolve_project_context_from_dirs`` — the authority that
    produces ``project_context_root`` — which accepts any leaf whose parent
    is named ``.memtomem``.  ``register_project_memory_dir`` writes the
    canonical ``memories``/``memories.local`` leaf, but ``config.d`` entries
    and hand-edited ``config.json`` files reach the resolver without it, and
    a stricter rule here would leave exactly those sources unhoisted.
    """
    windows_style = _looks_windows_shaped(path)
    normalized_path = _normalize_status_path(path, windows_style=windows_style)
    memory_parent, separator, _leaf = normalized_path.rpartition("/")
    if not separator:
        return None

    project_root, separator, marker = memory_parent.rpartition("/")
    if not separator or marker != ".memtomem":
        return None
    return project_root or "/"


def _status_source_matches_project_root(path: str, root: str) -> bool:
    """Return whether *path* belongs to exactly *root* across slash styles."""
    source_root = _status_source_project_root(path)
    if source_root is None:
        return False

    windows_style = _looks_windows_shaped(root)
    normalized_source_root = source_root.rstrip("/") or "/"
    normalized_root = _normalize_status_path(root, windows_style=windows_style)
    if not normalized_root:
        normalized_root = "/" if root.replace("\\", "/").startswith("/") else ""
    if not normalized_root:
        return False

    compared_source_root = (
        normalized_source_root.casefold() if windows_style else normalized_source_root
    )
    compared_root = normalized_root.casefold() if windows_style else normalized_root
    return compared_source_root == compared_root


def _prioritize_status_paths(paths: list[str], priority_root: str | None) -> list[str]:
    """Stable-partition paths so the active project's sources remain visible."""
    if not priority_root:
        return paths
    matches = [_status_source_matches_project_root(path, priority_root) for path in paths]
    active = [path for path, matches_root in zip(paths, matches, strict=True) if matches_root]
    if not active:
        return paths
    other = [path for path, matches_root in zip(paths, matches, strict=True) if not matches_root]
    return [*active, *other]


def _status_source_lines(
    label: str,
    paths: list[str],
    *,
    group_providers: bool,
    priority_root: str | None = None,
    keep_first: bool = False,
) -> list[StatusLine]:
    """Render one source tier as a count plus a bounded, readable list."""
    header_key = f"{label}:".ljust(17)
    if not paths:
        return [StatusLine("kv", key=header_key, value="0 (none)")]

    ordered_paths = _prioritize_status_paths(paths, priority_root)
    entries = _status_source_entries(
        ordered_paths,
        group_providers=group_providers,
        keep_first=keep_first,
    )
    shown = entries[:_MAX_STATUS_SOURCE_ROWS]
    lines = [StatusLine("kv", key=header_key, value=str(len(paths)))]
    lines.extend(StatusLine("source_item", value=f"  - {text}") for text, _ in shown)

    hidden_count = sum(count for _, count in entries[_MAX_STATUS_SOURCE_ROWS:])
    if hidden_count:
        lines.append(
            StatusLine(
                "source_hint",
                value=f"  … (+{hidden_count} more; use `mm status --json`)",
            )
        )
    elif any(count > 1 for _, count in shown):
        lines.append(
            StatusLine(
                "source_hint",
                value="  … (use `mm status --json` for full paths)",
            )
        )
    return lines


def iter_status_lines(data: dict) -> list[StatusLine]:
    """Lay out a ``collect_status_report`` dict as report lines."""
    cfg = data["config"]
    emb = cfg["embedding"]
    index = data["index"]
    runtime = data.get("runtime", {})

    lines = [
        StatusLine("title", value="memtomem Status"),
        StatusLine("rule", value="==============", meta={"tone": "title"}),
        StatusLine("kv", key="Storage:".ljust(11), value=str(cfg["storage_backend"])),
        StatusLine(
            "kv",
            key="DB path:".ljust(11),
            value=_shorten_status_path(cfg["db_path"]),
            meta={"value_fg": "cyan"},
        ),
        StatusLine("kv", key="Embedding:".ljust(11), value=f"{emb['provider']} / {emb['model']}"),
        StatusLine("kv", key="Dimension:".ljust(11), value=str(emb["dimension"])),
        StatusLine("kv", key="Top-K:".ljust(11), value=str(cfg["top_k"])),
        StatusLine("kv", key="RRF k:".ljust(11), value=str(cfg["rrf_k"])),
        StatusLine("kv", key="RRF weights: ", value=str(cfg.get("rrf_weights", "(unavailable)"))),
        StatusLine(
            "kv", key="BM25 candidates: ", value=str(cfg.get("bm25_candidates", "(unavailable)"))
        ),
        StatusLine(
            "kv", key="Dense candidates: ", value=str(cfg.get("dense_candidates", "(unavailable)"))
        ),
        StatusLine("kv", key="Watcher:".ljust(11), value=str(cfg["watcher_backend"])),
    ]
    # Absent from dicts built before the key existed (tests, older callers).
    if "inference" in data:
        lines.extend(_inference_status_lines(data["inference"]))
    lines += [
        StatusLine("blank"),
        StatusLine("section", value="Runtime context", meta={"tone": "plain"}),
        StatusLine("rule", value="---------------", meta={"tone": "plain"}),
        StatusLine(
            "kv",
            key="CWD:".ljust(17),
            value=(
                _shorten_status_path(str(runtime["cwd"])) if runtime.get("cwd") else "(unavailable)"
            ),
        ),
        StatusLine(
            "kv",
            key="Project root:".ljust(17),
            value=(
                _shorten_status_path(str(runtime["project_context_root"]))
                + (" (bound)" if runtime.get("project_context_source") == "bound" else "")
                if runtime.get("project_context_root")
                else "(unavailable: see warnings)"
                if runtime.get("project_context_source") == "unavailable"
                else "(none registered for CWD)"
            ),
        ),
    ]
    if "keyword_tokenizer" in runtime:
        lines.append(
            StatusLine(
                "kv", key="Keyword search:".ljust(17), value=str(runtime["keyword_tokenizer"])
            )
        )
    # Its own line: workflows read ``Project root:`` as a path with at most a
    # trailing `` (bound)``.
    if runtime.get("project_context_source") == "linked_worktree":
        lines.append(
            StatusLine(
                "kv",
                key="Linked worktree:".ljust(17),
                value="CWD is a git worktree of this project's main checkout",
            )
        )
    if shared := runtime.get("shared_daemon"):
        lines.append(
            StatusLine(
                "kv",
                key="Shared daemon:".ljust(17),
                value=(
                    f"{shared['name']} (pid {shared['pid']}, {shared['connections']} connection(s))"
                ),
            )
        )
        if shared.get("dependencies_differ"):
            lines.append(
                StatusLine(
                    "kv",
                    key="".ljust(17),
                    value=(
                        "this session's installed packages differ; the daemon's are in use. "
                        f"`mm daemon stop {shared['name']}` (without mm: `uvx --from memtomem "
                        f"mm daemon stop {shared['name']}`) ends every session sharing it, "
                        "and the next session to start brings up a daemon with its own"
                    ),
                )
            )
    elif fallback := runtime.get("shared_fallback"):
        lines.append(
            StatusLine(
                "kv",
                key="Shared daemon:".ljust(17),
                value=f"{fallback['name']} not joined ({fallback['reason']})",
            )
        )
    lines.extend(
        _status_source_lines(
            "User sources",
            [str(path) for path in cfg.get("memory_dirs", [])],
            group_providers=True,
            keep_first=True,
        )
    )
    lines.extend(
        _status_source_lines(
            "Project sources",
            [str(path) for path in cfg.get("project_memory_dirs", [])],
            group_providers=False,
            priority_root=(
                str(runtime["project_context_root"])
                if runtime.get("project_context_root")
                else None
            ),
        )
    )
    # #2519: read-only roots are indexed and searched like the tiers above, so
    # the report has to confirm they are registered. Omitted when unset —
    # unlike the two tiers above, most installs never configure one.
    read_only_dirs = [str(path) for path in cfg.get("read_only_memory_dirs", [])]
    if read_only_dirs:
        lines.extend(_status_source_lines("Read-only roots", read_only_dirs, group_providers=False))
    retain_dirs = [str(path) for path in cfg.get("retain_missing_dirs", [])]
    if retain_dirs:
        lines.extend(
            _status_source_lines("Retain-missing dirs", retain_dirs, group_providers=False)
        )
    lines += [
        StatusLine("blank"),
        StatusLine("section", value="Index stats", meta={"tone": "plain"}),
        StatusLine("rule", value="-----------", meta={"tone": "plain"}),
        StatusLine("kv", key="Total chunks:".ljust(15), value=str(index["total_chunks"])),
        StatusLine(
            "kv",
            key="Source files:".ljust(15),
            value=str(index["total_sources"]),
            suffix=(
                f" ({index['orphaned_sources']} orphaned, "
                f"{index.get('held_sources', 0)} held, "
                f"{index.get('pending_source_checks', 0)} pending; "
                "restore available sources with `mm index <path>`, or "
                "run `mm gc orphan-sources` to review missing ones)"
                if index.get("held_sources", 0) or index.get("pending_source_checks", 0)
                else f" ({index['orphaned_sources']} orphaned — run `mm gc orphan-sources`)"
                if index["orphaned_sources"]
                else ""
            ),
        ),
    ]
    archived = index.get("archived_sources", 0)
    if archived:
        lines.append(
            StatusLine(
                "kv",
                key="Archived:".ljust(15),
                value=str(archived),
                suffix=" (missing on disk, kept searchable by retain_missing_dirs)",
            )
        )

    coverage = index["dense_coverage"]
    if coverage is not None:
        percent = coverage["percent"]
        lines.append(
            StatusLine(
                "dense",
                key="Dense vectors:".ljust(15),
                value=f"{coverage['with_dense']}/{coverage['total']}",
                suffix=(
                    f" ({percent}%){_DENSE_HINTS.get(coverage['state'], '')}"
                    if percent is not None
                    else ""
                ),
                meta={"state": coverage["state"]},
            )
        )

    lines += [
        StatusLine("blank"),
        StatusLine("section", value="Immutable fields (set once at init)", meta={"tone": "warn"}),
        StatusLine("rule", value="------------------------------------", meta={"tone": "warn"}),
    ]
    for key, value in data["immutable"].items():
        lines.append(
            StatusLine(
                "immutable_kv",
                key=f"{key}:".ljust(21),
                value="(unset)" if value is None else str(value),
            )
        )
    lines.append(StatusLine("guidance", value=_IMMUTABLE_GUIDANCE))

    if data["warnings"]:
        lines += [
            StatusLine("blank"),
            StatusLine("section", value="Warnings", meta={"tone": "warn"}),
            StatusLine("rule", value="--------", meta={"tone": "warn"}),
        ]
        for warning in data["warnings"]:
            for i, (key, value) in enumerate(warning.items()):
                if isinstance(value, dict):
                    # stored/configured embedding sub-blocks
                    text = f"{value['provider']}/{value['model']} ({value['dimension']}d)"
                elif value is None:
                    text = "(unknown)"
                else:
                    text = str(value)
                prefix = "- " if i == 0 else "  "
                # ``ljust`` alone loses the key/value separator once the
                # key reaches the pad width (``same_parent:`` is exactly
                # 12 chars — #1935); guarantee at least one space while
                # keeping shorter keys byte-identical to the historic
                # layout.
                padded = f"{key}:".ljust(12)
                if not padded.endswith(" "):
                    padded += " "
                lines.append(StatusLine("warning_kv", key=prefix + padded, value=text))

    return lines


def render_status_report(data: dict) -> str:
    """Render a ``collect_status_report`` dict as plain report text."""
    return "\n".join(line.text for line in iter_status_lines(data))


async def format_status_report(app: AppContext) -> str:
    """Render the status report shared by ``mem_status`` and ``mm status``.

    Kept as a free function so the CLI wrapper (#382) can reuse the exact
    same formatting without going through MCP — both surface the same
    text so users learn one output and can recognize it in either place.
    """
    return render_status_report(await collect_status_report(app))


@mcp.tool()
@tool_handler
async def mem_status(
    ctx: CtxType = None,
    project_dir: str | None = None,
) -> str:
    """Show indexing statistics and current configuration summary.

    Reports storage, embedding and index counts, and warns about orphaned
    source files (gone from disk — run mem_cleanup_orphans).

    Configuration drift adds a ``Warnings`` block. Each entry has ``kind``
    (an open enum — tolerate unrecognised values), ``fix`` and an optional
    ``doc`` link. Some kinds add keys: embedding mismatches carry
    ``stored``/``configured``; ``concurrent_server_writers`` may carry
    ``same_parent``. Keys are stable across versions.

    Args:
        project_dir: Absolute path; adds its project and whether this server uses it.
    """
    app = await _get_app_initialized(ctx)
    if project_dir is None:
        return await format_status_report(app)
    try:
        directory = resolve_directory_argument(project_dir, "project_dir")
    except ValueError as invalid:
        return f"Error: {invalid}"
    return f"{await format_status_report(app)}\n\n{_directory_project_block(app, directory)}"


def _directory_project_block(app: AppContext, directory: Path) -> str:
    """Which project ``directory`` belongs to, for the workflows that name one by it.

    Paths are absolute here, not shortened as in the report: the workflows
    compare them. ``server_project`` compares with the project this server's
    project-scoped calls use, which a binding or another working directory can
    make a different one. It is judged as strictly as a project-scoped read
    judges it, so ``same`` is never said where that read would be refused.

    Every value stays on its line. ``directory`` has no line break
    (:func:`resolve_directory_argument`); a registered root that has one is
    printed escaped (:func:`one_line_path`).
    """
    from memtomem.runtime.project_context import _resolve_project_context_root

    lines = ["Project for directory", "---------------------", f"project_dir: {directory}"]
    try:
        found = project_of_directory(app.config.indexing.project_memory_dirs, directory)
    except (ProjectDirUnavailable, ProjectWorktreesUnreadable) as unknown:
        return "\n".join([*lines, "project_root: unknown", f"reason: {unknown}"])
    if found.root is None:
        return "\n".join([*lines, "project_root: none", "relation: none"])
    lines += [f"project_root: {one_line_path(found.root)}", f"relation: {found.relation}"]
    slug = project_slug(found.root.name)
    if slug is not None:
        lines.append(f"project_slug: {slug}")
    try:
        server_root = _resolve_project_context_root(app, scope="project_local")
    except (ProjectContextUnresolved, ProjectDirUnavailable) as unresolved:
        return "\n".join([*lines, "server_project: unknown", f"reason: {unresolved}"])
    if server_root is None:
        lines.append("server_project: none")
    elif server_root == found.root:
        lines.append("server_project: same")
    else:
        lines.append(f"server_project: different ({one_line_path(server_root)})")
    return "\n".join(lines)


class _ConfigSectionSnapshot:
    """Restore an MCP edit without replacing objects retained by components."""

    def __init__(self, section: BaseModel) -> None:
        self._section = section
        self._fields_set = section.model_fields_set.copy()
        self._values = {
            name: (value, copy.deepcopy(value))
            for name in type(section).model_fields
            for value in (getattr(section, name),)
        }

    @classmethod
    def capture(cls, config: Mem2MemConfig, key: str) -> _ConfigSectionSnapshot | None:
        from memtomem.config import MUTABLE_FIELDS

        section_name, _, field_name = key.partition(".")
        if section_name not in type(config).model_fields:
            return None
        if field_name not in MUTABLE_FIELDS.get(section_name, set()):
            return None
        section = getattr(config, section_name)
        if not isinstance(section, BaseModel) or field_name not in type(section).model_fields:
            return None
        return cls(section)

    def restore(self) -> None:
        # No disk access, validation, or await: even an invalid file must not
        # replace the pre-edit runtime or mask the original save exception.
        for name, (original, saved) in self._values.items():
            if isinstance(original, list):
                original[:] = saved
            elif isinstance(original, dict):
                original.clear()
                original.update(saved)
            setattr(self._section, name, original)
        self._section.__pydantic_fields_set__.clear()
        self._section.__pydantic_fields_set__.update(self._fields_set)


def _adopt_section(live: BaseModel, rebuilt: BaseModel) -> None:
    """Copy *rebuilt*'s values and explicit-field set onto *live* in place.

    Components hold the live section by reference, so it is updated rather
    than replaced. Pair with :class:`_ConfigSectionSnapshot` to undo.
    """
    for name in type(live).model_fields:
        setattr(live, name, getattr(rebuilt, name))
    live.__pydantic_fields_set__.clear()
    live.__pydantic_fields_set__.update(rebuilt.model_fields_set)


def _stored_identity_changed(snapshot: dict, on_disk: dict) -> bool:
    """Whether the file's stamp names another embedding than *snapshot* does.

    *snapshot* is ``embedding_mismatch["stored"]`` from this server's open;
    *on_disk* is ``read_embedding_stamp_fresh()``. A row missing on disk says
    nothing, and ONNX model aliases are one identity.
    """
    from memtomem.embedding.identity import same_embedding_model

    if on_disk["dimension"] is not None and on_disk["dimension"] != snapshot["dimension"]:
        return True
    if not (on_disk["provider"] or on_disk["model"]):
        return False
    if on_disk["provider"].lower() != (snapshot["provider"] or "").lower():
        return True
    return not same_embedding_model(
        snapshot["provider"], snapshot["model"], on_disk["provider"], on_disk["model"]
    )


def _revert_refusal(reason: str) -> ValueError:
    return ValueError(
        f"Cannot revert to the stored embedding: {reason}. Nothing was changed; "
        "remove the conflicting setting and retry."
    )


async def _revert_candidate(
    config: Mem2MemConfig, stored: dict, *, vector_count: int
) -> tuple[EmbeddingConfig, BaseModel]:
    """Build and check the sections a revert to *stored* would run, off to the side.

    Returns ``(embedding, indexing)`` candidates; the live config is not
    touched. Everything that can refuse the revert runs here, so a refusal
    leaves nothing to roll back:

    * the embedding section is rebuilt through the validator, so the stored
      model gets its own generated CPU profile and a kept explicit field it
      cannot take is refused (#2609);
    * the indexing budget the stored model generates (E5's 384/512-token
      chunks, or the generic ones for any other model) goes through the
      startup builder and validator. Keeping the running model's budget left,
      after a bge-m3 to E5 revert, 8192-token chunks under a 512-token cap.

    * when the store holds vectors (*vector_count*), the kept
      ``onnx_variant`` / ``onnx_artifact_path`` must be the variant they were
      built with (#2617). Only the variant component of the stored policy is
      read: the rest may have been backfilled by whichever config first
      opened the store. An empty store is not checked; the caller records
      the rebuilt policy on it instead.
    """
    from pydantic import ValidationError

    from memtomem.chunking.bounded import validate_budget_configuration
    from memtomem.config import stored_policy_variant_conflict, validation_error_message
    from memtomem.config_signature import restamp_embedding
    from memtomem.embedding.profiles import apply_e5_defaults

    refuse = _revert_refusal

    def observed() -> tuple[object, ...]:
        embedding, indexing = config.embedding, config.indexing
        return (
            id(embedding),
            embedding.model_dump(),
            frozenset(embedding.model_fields_set),
            id(indexing),
            indexing.model_dump(),
            frozenset(indexing.model_fields_set),
        )

    before = observed()
    try:
        embedding = restamp_embedding(config.embedding, stored)
    except ValidationError as exc:
        raise refuse(validation_error_message(exc)) from exc
    if vector_count:
        conflict = stored_policy_variant_conflict(stored.get("policy_fingerprint"), embedding)
        if conflict:
            raise refuse(conflict)
    candidate = config.model_copy(deep=True)
    candidate.embedding = embedding.model_copy(deep=True)
    try:
        apply_e5_defaults(candidate)
        # Resolves the chunk tokenizer, which can download; startup runs the
        # same check off the loop.
        await asyncio.to_thread(validate_budget_configuration, candidate)
    except ValidationError as exc:
        raise refuse(validation_error_message(exc)) from exc
    except ValueError as exc:
        raise refuse(str(exc)) from exc
    # ``mem_config`` edits sections without ``_config_lock``, so one can land
    # during the await above. The candidates were built from the sections as
    # they were; adopting them now would silently undo that edit.
    if observed() != before:
        raise ValueError(
            "Cannot revert to the stored embedding: the configuration changed while "
            "the revert was being checked. Nothing was changed; retry."
        )
    return embedding, candidate.indexing


@mcp.tool()
@tool_handler
@register("admin")
async def mem_config(
    key: str | None = None,
    value: str | None = None,
    persist: bool = False,
    ctx: CtxType = None,
) -> str:
    """View or update memtomem configuration values.

    Args:
        key: Dot-notation key to read or write (e.g. "search.default_top_k").
             If omitted, returns the full configuration as JSON.
        value: New value to assign. Omit to read the current value.
        persist: If True, save the change to ~/.memtomem/config.json so it
                 survives server restarts. Default is runtime-only.
    """
    app = await _get_app_initialized(ctx)

    if key == "rerank.enabled" and value is not None:
        return await _set_rerank_enabled(app, value, persist)

    if key and value is not None:
        snapshot = _ConfigSectionSnapshot.capture(app.config, key) if persist else None
        result = _set_config_key(app.config, key, value)
        # Side effects for specific field changes
        if result.startswith("Set "):
            # Persist FIRST when requested, before any runtime fanout. If the
            # save fails (validation, or a cross-process lock timeout now that
            # save_config_overrides can raise TimeoutError — issue #1567) we
            # revert the config field and return early, so the tokenizer/FTS
            # rebuild below never runs. Otherwise a failed persist would leave
            # the FTS index and tokenizer ahead of the reverted config, and the
            # "rolled back" message would be a lie. Mirrors the CLI
            # ``mm config set`` ordering (persist, then fanout).
            receipt = None
            if persist:
                try:
                    receipt = _save_or_restore(app.config, snapshot, key)
                except _PersistRefused as refused:
                    return str(refused)

            # Invalidate search cache so changes take effect immediately.
            app.search_pipeline.invalidate_cache()
            if key == "embedding.onnx_batch_size":
                publish_onnx_batch_size(app.embedder, app.config.embedding.onnx_batch_size)
            # Rebuild FTS index when tokenizer changes.
            if key == "search.tokenizer":
                try:
                    result += await _rebuild_fts_for_tokenizer(app)
                finally:
                    # Results cached while the rebuild waited or ran were
                    # ranked against the index as it was then.
                    app.search_pipeline.invalidate_cache()

            suffix = _persistence_suffix(key, receipt)
            result += suffix
        return result

    config_dict = mask_secrets(app.config.model_dump())

    if key:
        parts = key.split(".")
        node: object = config_dict
        for part in parts:
            if isinstance(node, dict) and part in node:
                node = node[part]
            else:
                return f"Key '{key}' not found in configuration."
        return f"{scrub_text(key)} = {scrub_text(str(node))}"

    import json

    def _serialize(obj: object) -> object:
        if isinstance(obj, Path):
            return str(obj)
        if isinstance(obj, (set, frozenset)):
            return list(obj)
        return obj

    return json.dumps(config_dict, indent=2, default=_serialize)


async def _rebuild_fts_for_tokenizer(app: AppContext) -> str:
    """Rebuild the FTS index for ``search.tokenizer`` and describe the outcome.

    The switch happens inside the admitted rebuild, with the value configured
    at admission (#3193), so a rebuild refused while another task holds the
    writer leaves the live tokenizer, and the index built for it, as they
    were. Re-running the same call retries: this tool rebuilds on every set.
    """
    requested = app.config.search.tokenizer
    storage = app.storage
    try:
        count = await storage.rebuild_fts(tokenizer=lambda: app.config.search.tokenizer)
    except TransactionOwnedError:
        return (
            f"\nFTS index not rebuilt: another write was still in progress; this "
            f"process's search still uses {storage.fts_tokenizer_effective}. Re-run this "
            f"call to retry."
        )
    # Name the tokenizer the rows were built with: a kiwipiepy rebuild in a
    # process where the extra cannot be imported falls back to unicode61
    # mid-pass and otherwise reports success in the same words (#3385).
    live = storage.fts_tokenizer
    built = storage.fts_tokenizer_effective
    message = f"\nFTS index rebuilt with {built} ({count} chunks)."
    if live != requested:
        # A newer setting was installed while this call waited, and the
        # rebuild used that one.
        message += (
            f"\nnote: search.tokenizer was set to {live} while this call waited, which "
            f"superseded {requested}."
        )
    if built != live:
        message += (
            f"\nwarning: {live} is unavailable (not installed), so this "
            f"rebuild and every query in this process fall back to {built}. "
            f"Install it, restart the server, and rebuild for a {live} "
            f"index."
        )
    return message


#: Closes of rerankers ``_set_rerank_enabled`` built but never installed.
_UNPUBLISHED_RERANKER_CLOSES: set[asyncio.Task] = set()


class _PersistRefused(Exception):
    """A ``persist=True`` save failed in a way the caller reports, not raises."""


def _save_or_restore(
    config: Mem2MemConfig, snapshot: _ConfigSectionSnapshot | None, key: str
) -> SaveReceipt:
    """Save the runtime config, restoring *snapshot* if the save fails.

    Writes only the sections MCP may change (:func:`mcp_saved_fields`), so the
    file keeps its own ``session_trace`` settings.

    Timeouts and validation failures become :class:`_PersistRefused` with the
    message ``mem_config`` returns; anything else propagates after the restore.
    """
    from memtomem.config import (
        UnsavedDependencyError,
        UnusableConfigFileError,
        save_config_overrides,
    )

    try:
        return save_config_overrides(config, mcp_saved_fields(), changed={key})
    except Exception as e:
        if snapshot is not None:
            snapshot.restore()
        if isinstance(e, TimeoutError):
            raise _PersistRefused(
                "Could not persist config: another process is writing "
                "config.json. Runtime change rolled back; retry in a moment."
            ) from e
        if isinstance(e, UnusableConfigFileError) and not isinstance(e, UnsavedDependencyError):
            # This process keeps the config it loaded, so after the file is
            # fixed a save would write its older values over the new ones.
            raise _PersistRefused(
                f"Failed to persist config: {e}. Runtime change rolled back. Once the file is "
                "usable, restart the MCP server before saving again."
            ) from e
        if isinstance(e, ValueError):
            raise _PersistRefused(
                f"Failed to persist config: {e}. Runtime change rolled back."
            ) from e
        raise


async def _set_rerank_enabled(app: AppContext, value: str, persist: bool) -> str:
    """Set ``rerank.enabled`` and make the running pipeline match it (#3098).

    The pipeline reranks iff it holds a reranker instance, so changing the
    config flag alone left it reranking after "off" (sending queries to a
    remote reranker) or never reranking after "on".

    Toggles are serialized on ``_rerank_toggle_lock``, which spans the model
    load, so the last call wins. Live config is not touched until the load
    has finished: other keys are edited without a lock, and an uncommitted
    ``enabled`` could be saved by their ``persist=True`` or erased by their
    rollback. From the pipeline re-read to ``swap_reranker``'s publication
    the commit has no await, and neither has ``_revert_to_stored``'s read of
    ``rerank.enabled`` through its publication, so the two cannot interleave.
    The decision compares the requested state with what the pipeline does,
    not with the old config value, so asking for the state you want also
    repairs a divergence.
    """
    from memtomem.search.reranker.base import close_reranker_safely
    from memtomem.search.reranker.factory import create_reranker, load_reranker

    key = "rerank.enabled"
    async with app._rerank_toggle_lock:
        probe = app.config.model_copy(update={"rerank": app.config.rerank.model_copy(deep=True)})
        checked = _set_config_key(probe, key, value)
        if not checked.startswith("Set "):
            return checked
        want = probe.rerank.enabled
        candidate = None
        try:
            if want and not app.search_pipeline.rerank_active:
                try:
                    candidate = create_reranker(probe.rerank)
                    await load_reranker(candidate)
                except Exception as exc:
                    return f"Cannot enable reranking: {exc}. Nothing was changed."

            # No await from here until swap_reranker has published.
            pipeline = app.search_pipeline
            active = pipeline.rerank_active
            snapshot = _ConfigSectionSnapshot(app.config.rerank)
            result = _set_config_key(app.config, key, value)
            if not result.startswith("Set "):
                return result
            receipt = None
            if persist:
                try:
                    receipt = _save_or_restore(app.config, snapshot, key)
                except _PersistRefused as refused:
                    return str(refused)
            result += _persistence_suffix(key, receipt)
            if want != active:
                install, candidate = (candidate if want else None), None
                await pipeline.swap_reranker(install, app.config.rerank if want else None)
                state = "on" if want else "off"
                result += f"\nReranking is now {state} for new searches on this server."
            pipeline.invalidate_cache()
            return result
        finally:
            if candidate is not None:
                # Unused, refused, or cancelled during the load. Shielded so a
                # second cancellation cannot skip the close, and tracked so the
                # task outlives a caller that stops awaiting it.
                closing = track_task(
                    asyncio.create_task(close_reranker_safely(candidate)),
                    _UNPUBLISHED_RERANKER_CLOSES,
                )
                await asyncio.shield(closing)


def _persistence_suffix(key: str, receipt: "SaveReceipt | None") -> str:
    """:func:`memtomem.config.persistence_suffix`, shared with the web config route."""
    from memtomem.config import persistence_suffix

    return persistence_suffix(key, receipt)


async def _revert_to_stored(app: AppContext) -> str:
    """Switch the runtime embedder to match stored DB settings (non-destructive).

    Publish-first, then retire: the new embedder/pipeline/engine generation is
    installed on the ``Components`` container before the old one is closed
    (the ``swap_reranker`` contract, #1777). Without the close, every revert
    leaked the retired ONNX InferenceSession plus its dedicated executor
    thread and the retired pipeline's reranker; without the watcher rebind,
    auto-reindexes kept running through the retired engine and embedder while
    cache invalidation hit a pipeline nobody queries.

    The retirement is lease-counted (#2180): a search or index run that entered
    before the swap holds the old generation, so the close waits for its last
    release instead of pulling the embedder out from under it. With nothing in
    flight the close still runs inline here — retirement never waits on a
    timeout. The embedder users outside the pipeline and the engine —
    ``mem_conflicts``, formation, bundle import, and model warmup — count into
    the same handle since #2199, so the accounting covers every production path
    that reaches the embedder. The dedup scanner is not one: it searches with
    stored vectors and never embeds.

    Serialized on ``app._config_lock``: without it, two concurrent reverts
    both observe the mismatch, both publish a generation, and the loser
    closes the winner's freshly published embedder while requests use it.
    The mismatch is cleared in the same synchronous phase as publication —
    before the first retirement ``await`` — so a second caller entering the
    lock sees "nothing to revert" rather than a repeatable swap.
    """
    from memtomem.embedding.factory import create_embedder
    from memtomem.indexing.engine import IndexEngine
    from memtomem.search.dedup import DedupScanner
    from memtomem.runtime.components import create_search_pipeline

    async with app._config_lock:
        return await _revert_to_stored_locked(
            app, create_embedder, IndexEngine, DedupScanner, create_search_pipeline
        )


async def _revert_to_stored_locked(
    app: AppContext, create_embedder, IndexEngine, DedupScanner, create_search_pipeline
) -> str:
    from memtomem.config import embedding_policy_fingerprint
    from memtomem.embedding.identity import require_complete_embedding_identity
    from memtomem.embedding.profiles import PROFILE_INDEXING_FIELDS
    from memtomem.runtime.components import _close_resource
    from memtomem.search.reranker.factory import create_reranker

    storage = app.storage
    config = app.config
    mismatch = storage.embedding_mismatch
    if mismatch is None:
        # Nothing to swap, but this is still the non-destructive retry for a
        # service whose recovery start failed on an earlier reset (#2181).
        # Without it the only in-process retry would be ``apply_current``,
        # which drops every vector to restart a scheduler.
        await app.recover_from_degraded()
        return "No mismatch detected — nothing to revert."

    stored = mismatch["stored"]
    require_complete_embedding_identity(stored["provider"], stored["model"])
    # ``stored`` is the stamp as this server saw it at open. Another process
    # may have restamped or filled the store since, so what the vectors were
    # built with is read from the file (#2617), and re-checked under the write
    # lock just before publishing (``confirm_embedding_stamp`` below).
    on_disk = await storage.read_embedding_stamp_fresh()
    if _stored_identity_changed(stored, on_disk):
        raise _revert_refusal(
            "the database now records "
            f"{on_disk['provider'] or 'unknown'}/{on_disk['model'] or 'unknown'} "
            f"({on_disk['dimension']}d), not the embedding this server read when it "
            "opened it; restart the server so it reads the current one"
        )
    stored = {
        **stored,
        "policy_fingerprint": on_disk["policy_fingerprint"],
        "max_sequence_tokens": (
            on_disk["max_sequence_tokens"]
            if on_disk["max_sequence_tokens"] is not None
            else stored.get("max_sequence_tokens")
        ),
    }
    vector_count = on_disk["vectors"]
    # Vectors without a recorded policy (#2619): adopting ``""`` as the runtime
    # policy would switch off the write fence, so a later restamp by another
    # process could no longer stop this server writing under the wrong one.
    if vector_count and not on_disk["policy_fingerprint"]:
        raise _revert_refusal(
            "the database does not record the embedding policy its vectors were "
            "built with; restart with the stored provider configured so it records "
            'one, or reset with mem_embedding_reset(mode="apply_current")'
        )
    restamped, restamped_indexing = await _revert_candidate(
        config, stored, vector_count=vector_count
    )
    stored_policy = stored["policy_fingerprint"]
    stored_max_tokens = stored["max_sequence_tokens"]
    # An empty store's policy row may be a backfill from another config. Left
    # in place, the vectors this revert goes on to index would sit under it, so
    # the store records the policy the revert runs instead (#2617).
    adopt_policy: str | None = None
    if not vector_count:
        try:
            rebuilt_policy = embedding_policy_fingerprint(restamped)
        except ValueError as exc:
            raise _revert_refusal(str(exc)) from exc
        if rebuilt_policy != stored_policy:
            adopt_policy = rebuilt_policy
            stored_policy, stored_max_tokens = rebuilt_policy, restamped.max_sequence_tokens

    # ``app.embedder`` / ``app.search_pipeline`` / ``app.index_engine`` are
    # read-only properties that proxy to ``app._components.<name>`` (#399
    # Phase 1). Direct assignment would raise ``AttributeError``. The
    # ``Components`` dataclass is mutable, so we swap fields on the inner
    # container and the properties pick up the new values automatically.
    # ``app.storage`` above already dereferenced ``_components``, so the
    # container is guaranteed non-None by the time we reach here.
    runtime_app = app._runtime_owner or app
    comp = runtime_app._components
    assert comp is not None, (
        "_revert_to_stored called before ensure_initialized — "
        "handler must go through _get_app_initialized"
    )
    old_embedder = comp.embedder
    old_pipeline = comp.search_pipeline
    # The new triple counts its in-flight users on a fresh handle (#2180).
    # Once the components below are published nothing new can reach the old
    # handle through ``app.*``, so its count only falls from here — except for
    # a caller that read the components before the swap and enters afterwards,
    # which keeps the pre-#2180 exposure.
    old_generation = comp.generation
    assert old_generation is not None, "Components.__post_init__ always sets a generation"
    new_generation = ComponentGeneration()

    # Build, then publish. The stored identity is applied to the live config
    # before the embedder is built because the network providers hold that
    # ``EmbeddingConfig`` by reference and read runtime-mutable fields from it
    # per call (OpenAI's ``batch_size`` / ``max_concurrent_batches``) — an
    # embedder built from a copy would detach from later config edits. Every
    # fallible constructor of the new generation then runs into locals, and a
    # failure in any of them rolls the fields back before anything is
    # published: a rejected stamp in ``create_embedder`` (#2421), or a namespace
    # rule glob ``IndexEngine`` cannot compile (#2428). Publishing each part as
    # it was built left a mixed generation when a later constructor raised —
    # with that glob, the engine stayed on the old embedder and generation
    # while the config, embedder and pipeline had moved on.
    #
    # No await may expose the transient fields: publish on success, or
    # restore them before closing unpublished resources on failure (#2433).
    new_embedder = None
    new_reranker = None
    new_pipeline = None
    embedding = config.embedding
    indexing = config.indexing
    # The candidates were built and checked above (``_revert_candidate``).
    # Adopt them in place: components hold both sections by reference. Only
    # the profile-derived indexing fields move, written without marking them
    # explicit, so ``memory_dirs`` and the other lists keep their identity.
    prior_embedding = _ConfigSectionSnapshot(embedding)
    prior_indexing = _ConfigSectionSnapshot(indexing)
    prior_identity = (
        storage._embedding_provider,
        storage._embedding_model,
        storage._embedding_policy_fingerprint,
        storage._embedding_max_sequence_tokens,
    )
    prior_budget = storage._chunk_budget_config
    _adopt_section(embedding, restamped)
    for name in PROFILE_INDEXING_FIELDS:
        object.__setattr__(indexing, name, getattr(restamped_indexing, name))
    storage._embedding_provider = stored["provider"]
    storage._embedding_model = stored["model"]
    storage._embedding_policy_fingerprint = stored_policy
    storage._embedding_max_sequence_tokens = stored_max_tokens
    # What ``configure_chunk_budget`` stores, set here so the rollback below
    # can undo it without an await; the budget was validated above.
    storage._chunk_budget_config = indexing.model_copy(deep=True)
    try:
        new_embedder = create_embedder(embedding)
        # The storage above adopts the stored policy as recorded, which can be
        # spelled differently from the one the config yields (a backfilled
        # row). The embedder must carry the adopted one, or its own searches
        # would be refused (#4439).
        new_identity = embedder_identity(new_embedder)
        if new_identity is not None:
            bind_embedding_identity(
                new_embedder, replace(new_identity, policy_fingerprint=stored_policy or "")
            )
        if config.rerank.enabled:
            new_reranker = create_reranker(config.rerank)
        new_pipeline = create_search_pipeline(
            config,
            storage=storage,
            embedder=new_embedder,
            reranker=new_reranker,
            llm_provider=app.llm_provider,
            generation=new_generation,
        )
        new_engine = IndexEngine(
            storage=storage,
            embedder=new_embedder,
            config=config.indexing,
            namespace_config=config.namespace,
            progress_threshold=config.embedding.progress_threshold,
            # Preserve the LLM provider on rebuild — the engine consumes it
            # for the per-source AI summary path (``maybe_update_ai_summary``
            # in ``_index_file``), and dropping it here would silently
            # disable summary generation after every embedding-reset /
            # revert-to-stored until the server restart re-runs
            # ``component_factory.create_components``.
            llm=app.llm_provider,
            generation=new_generation,
            # A component setting, not a config field: carry it over, or the
            # rebuilt engine would put the labels back (#3209).
            chunk_source_labels=comp.index_engine._chunk_source_labels,
        )
        # Storage-only since the scan stopped embedding; rebuilt with the rest
        # so a construction failure still rolls back before any publication.
        new_dedup_scanner = (
            DedupScanner(storage=storage) if runtime_app.dedup_scanner is not None else None
        )
        # Last, so every constructor that can fail has run: once this commits,
        # nothing below undoes it. Under the write lock it re-reads what the
        # checks above were decided on, and records the adopted policy in the
        # same transaction.
        if not storage.confirm_embedding_stamp(
            on_disk,
            adopt_policy=adopt_policy,
            max_sequence_tokens=stored_max_tokens if adopt_policy is not None else None,
        ):
            raise _revert_refusal(
                "another process changed the stored embedding or its vectors while "
                "the revert was being checked; retry"
            )
    except BaseException:
        prior_embedding.restore()
        prior_indexing.restore()
        (
            storage._embedding_provider,
            storage._embedding_model,
            storage._embedding_policy_fingerprint,
            storage._embedding_max_sequence_tokens,
        ) = prior_identity
        storage._chunk_budget_config = prior_budget
        # Only unpublished resources belong to this rollback. The pipeline
        # owns its reranker once built; closing both would double-close it.
        # Match startup cleanup: attempt every close and retain the original
        # construction exception, including cancellation.
        await _close_resource(new_pipeline, "unpublished search pipeline")
        if new_pipeline is None:
            await _close_resource(new_reranker, "unpublished reranker")
        await _close_resource(new_embedder, "unpublished embedder")
        raise

    comp.embedder = new_embedder
    comp.generation = new_generation
    comp.search_pipeline = new_pipeline
    comp.index_engine = new_engine
    # The watcher captured the old engine/pipeline at init (server/context.py);
    # without a rebind it keeps the retired generation alive and doing work
    # after this swap.
    watcher = runtime_app._watcher
    if watcher is not None:
        watcher.rebind(new_engine, new_pipeline)
    if new_dedup_scanner is not None:
        runtime_app._dedup_scanner = new_dedup_scanner

    # Publication is complete: clear the mismatch in the same synchronous
    # phase, before the first retirement ``await``, so a concurrent caller
    # (serialized behind _config_lock) observes "nothing to revert" instead
    # of swapping — and closing — this freshly published generation.
    storage.clear_embedding_mismatch()

    # Start what degraded startup skipped (#2181). Placed here, not after the
    # retirement loop below: that loop re-raises a deferred cancellation, which
    # would skip recovery entirely. It has to run after the rebind above so the
    # watcher starts against the new generation, not the retired one.
    # Its own cancellation joins the deferred accumulation rather than
    # propagating here — a cancel mid-recovery must not skip the retirement
    # closes and reintroduce the #2176 leak.
    first_cancel: asyncio.CancelledError | None = None
    try:
        await app.recover_from_degraded()
    except asyncio.CancelledError as exc:
        first_cancel = exc

    # New generation is published everywhere — retire the old one. A close
    # that fails must not fail the revert the user asked for: the swap
    # already happened, so log and continue (the leak is then no worse than
    # the pre-close behavior). Cancellation is accumulated and deferred
    # (the lifespan teardown pattern): every retirement step is attempted
    # even when this task is cancelled mid-close, then the cancellation
    # propagates.
    async def _close_old_generation() -> None:
        cancelled: asyncio.CancelledError | None = None
        for resource, label in ((old_pipeline, "search pipeline"), (old_embedder, "embedder")):
            close = getattr(resource, "close", None)
            if close is None:
                continue
            try:
                await close()
            except asyncio.CancelledError as exc:
                if cancelled is None:
                    cancelled = exc
            except Exception:
                logger.warning(
                    "Failed to close the retired %s after revert_to_stored; "
                    "its resources are leaked until restart",
                    label,
                    exc_info=True,
                )
        if cancelled is not None:
            raise cancelled

    # Tracked before the retire call so shutdown can still close this
    # generation if its last leaseholder never releases (#2180).
    comp.retired_generations.append(old_generation)
    pending_close = old_generation.retire(_close_old_generation)
    if pending_close is not None:
        # Idle: close inline, exactly as the pre-#2180 revert did.
        try:
            await pending_close
        except asyncio.CancelledError as exc:
            if first_cancel is None:
                first_cancel = exc
    else:
        # In flight: the last release runs the close as a background task, so
        # this revert returns without waiting on it. A cancellation raised
        # there ends that task instead of this call — nothing to accumulate.
        logger.info(
            "revert_to_stored: %d in-flight lease(s) on the retired generation; "
            "deferring its close to the last release",
            old_generation.leases,
        )
    # The entry above is only needed while its close is outstanding. An
    # inline close is already done by now, so pruning here keeps the list to
    # the generations shutdown actually has to drain instead of growing it by
    # one per revert (#2201).
    prune_settled_generations(comp)
    if first_cancel is not None:
        raise first_cancel

    return (
        f"Reverted to stored DB settings: "
        f"{stored['provider']}/{stored['model']} ({stored['dimension']}d). "
        f"Search should work normally now."
    )


@mcp.tool()
@tool_handler
@register("admin")
async def mem_embedding_reset(
    mode: str = "status",
    ctx: CtxType = None,
) -> str:
    """Check or resolve embedding configuration mismatches between DB and current config.

    Args:
        mode: One of:
            - "status" (default): Show DB stored values vs current config.
            - "apply_current": Reset DB to current config. DESTRUCTIVE — deletes all vectors, re-index required.
            - "revert_to_stored": Switch runtime embedder to match DB stored values. Non-destructive.
    """
    from memtomem.config import (
        incomplete_embedding_identity_reason,
        rejected_embedding_sections,
    )
    from memtomem.embedding.identity import embedding_identity_complete, embedding_identity_label

    app = await _get_app_initialized(ctx)

    if mode not in ("status", "apply_current", "revert_to_stored"):
        return f"Invalid mode '{mode}'. Use: status, apply_current, or revert_to_stored."

    config = app.config

    if mode == "status":
        stored = getattr(app.storage, "stored_embedding_info", None)
        mismatch = getattr(app.storage, "embedding_mismatch", None)
        lines = ["Embedding Status"]
        if stored:
            lines.append(
                "  DB stored:  "
                + scrub_text(
                    f"{embedding_identity_label(stored['provider'], stored['model'])} "
                    f"({stored['dimension']}d)"
                )
            )
            if stored.get("max_sequence_tokens") is not None:
                lines.append(f"  DB max sequence tokens: {stored['max_sequence_tokens']}")
        lines.append(
            "  Config:     "
            + scrub_text(
                f"{config.embedding.provider}/{config.embedding.model} "
                f"({config.embedding.dimension}d)"
            )
        )
        lines.append(f"  Config max sequence tokens: {config.embedding.max_sequence_tokens}")
        rejected = rejected_embedding_sections(config)
        incomplete = None if rejected else incomplete_embedding_identity_reason(config)
        if rejected:
            lines.append("\nWarning: Part of the config could not be used!")
            lines.extend(f"  {line}" for line in rejected)
            lines.append(
                "  The Config lines above are the settings in effect without what is listed here. "
                "The reset is refused until every file named is fixed and the MCP server restarted."
            )
        elif incomplete is not None:
            lines.append("\nWarning: Configured embedding identity is incomplete!")
            lines.append(f"  {incomplete}")
            lines.append("  The reset is refused until it is fixed and the MCP server restarted.")
        blocked = bool(rejected) or incomplete is not None
        if mismatch is None:
            if not blocked:
                lines.append("\nNo mismatch — DB and config are in sync.")
        else:
            lines.append("\nWarning: Mismatch detected!")
            if mismatch.get("changed_while_open"):
                # Neither option below: both act from the settings this server
                # started with, which the store has moved away from (#4444).
                lines.append(f"  To fix it, {STALE_PROCESS_FIX}.")
                return "\n".join(lines)
            if not blocked:
                chunks, vectors = await embedding_reset_counts(app.storage)
                if store_has_nothing_to_reset(chunks, vectors):
                    # #2423: an empty store loses nothing to the reset; saying
                    # "destructive" there sends the caller looking for a backup.
                    lines.append(
                        '  -> "apply_current": reset DB to config. This store currently holds '
                        "no chunks or vectors."
                    )
                else:
                    lines.append(
                        '  -> "apply_current": reset DB to config (destructive, re-index needed)'
                    )
                    if chunks is not None:
                        lines.append(f"     {embedding_reset_cost(chunks, vectors)}")
            if stored and not embedding_identity_complete(stored["provider"], stored["model"]):
                lines.append(
                    "  Revert-to-stored is unavailable: the stored identity is incomplete."
                )
            else:
                lines.append(
                    '  -> "revert_to_stored": switch embedder to match DB (non-destructive)'
                )
        return "\n".join(lines)

    if mode == "apply_current":
        from memtomem.config import embedding_reset_refusal
        from memtomem.embedding.identity import EmbeddingIdentity
        from memtomem.errors import ConfigError

        # This server keeps the config it loaded at startup, so a fixed file
        # counts only after a restart.
        refusal = embedding_reset_refusal(
            config, after_fix="restart the MCP server and call this tool again"
        )
        if refusal is not None:
            raise ConfigError(refusal)

        was_empty = store_has_nothing_to_reset(*await embedding_reset_counts(app.storage))
        applied = EmbeddingIdentity.from_config(config.embedding)
        # The live embedder keeps the artifact it was built on, so a stamp taken
        # from replaced files would describe vectors it does not make (#4445).
        built_on = getattr(app.embedder, "expected_artifact", None)
        if isinstance(built_on, str) and applied.artifact_digest != built_on:
            raise ConfigError(
                "Embedding reset refused; nothing was changed. The ONNX artifact files changed "
                "after this server started, and its embedder was built for the earlier ones. "
                "Restart the MCP server; if it then reports an embedding mismatch, run the reset "
                "there."
            )
        await app.storage.reset_embedding_meta(
            dimension=applied.dimension,
            provider=applied.provider,
            model=applied.model,
            policy_fingerprint=applied.policy_fingerprint,
            max_sequence_tokens=config.embedding.max_sequence_tokens,
        )
        # The live embedder may carry a policy an earlier revert adopted.
        bind_embedding_identity(app.embedder, applied)
        # The mismatch is cleared, so the background loops a degraded startup
        # skipped can run again (#2181). Called unconditionally: on a context
        # that already recovered this no-ops, and it is also the retry path
        # for a service whose earlier recovery start failed.
        await app.recover_from_degraded()
        # The remedy names the CLI because re-embedding a whole tree is a
        # long, interruptible job better run from a shell than from a tool
        # call holding a client's turn open. It is no longer a safety caveat:
        # both paths preserve each file's stored namespace, including under a
        # session (ADR-0033, #2104).
        if was_empty:
            # Counted before the reset, outside its transaction: this says
            # what was observed, not what the reset itself removed.
            return (
                f"DB reset to {config.embedding.provider}/{config.embedding.model} "
                f"({config.embedding.dimension}d). No chunks or vectors were found when "
                "checked before the reset. If anything was indexed since, re-embed with "
                "`mm index --force <memory_dir>` (CLI) or mem_index(force=true)."
            )
        return (
            f"DB reset to {config.embedding.provider}/{config.embedding.model} "
            f"({config.embedding.dimension}d). All vectors deleted — re-embed "
            "with `mm index --force <memory_dir>` (CLI) or "
            "mem_index(force=true); either way each file keeps the namespace "
            "its chunks are stored under. Until the re-embed runs, dense "
            "search finds nothing."
        )

    # mode == "revert_to_stored"
    return await _revert_to_stored(app)


@mcp.tool()
@tool_handler
@register("admin")
async def mem_reset(
    confirm: bool = False,
    ctx: CtxType = None,
) -> str:
    """Delete ALL data (chunks, sessions, history, etc.) and reinitialize the DB.

    Embedding configuration is preserved. A re-index is required afterwards.

    Args:
        confirm: Must be True to proceed. Prevents accidental data loss.
    """
    if not confirm:
        app = await _get_app_initialized(ctx)
        stats = await app.storage.get_stats()
        total = stats.get("total_chunks", 0)
        return (
            f"Database has {total} chunks. "
            "This will permanently delete ALL data. "
            "Pass confirm=True to proceed."
        )

    app = await _get_app_initialized(ctx)
    deleted = await app.storage.reset_all()
    summary = ", ".join(f"{t}: {c}" for t, c in deleted.items() if c > 0)
    return f"Database reset complete. Deleted: {summary or 'empty'}. Run mem_index to re-index."


@tool_handler
@register("admin")
async def mem_version(
    ctx: CtxType = None,
) -> str:
    """Return server version and supported capabilities for protocol negotiation.

    Used by external systems (e.g. memtomem-stm) to discover which features
    are available before using them. Callable via mem_do(action="version").
    """
    runtime_profile = collect_runtime_profile()
    return json.dumps(
        {
            "version": __version__,
            "capabilities": {
                "search_formats": ["compact", "verbose", "structured"],
                "context_compose": {"schema_version": 4},
                "candidate_propose": {"schema_version": 1},
                "runtime_profile": {"schema_version": 1},
                "hermes_mirror": {"schema_version": 1},
                "search_deadline_ms": True,
                "namespace_selectors": [NON_SYSTEM_NAMESPACES],
            },
            "runtime_profile": runtime_profile,
        },
        ensure_ascii=False,
    )
