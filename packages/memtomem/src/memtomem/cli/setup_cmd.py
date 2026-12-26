"""``mm setup`` — one command from an installed package to a memory an agent can find.

It asks nothing: it creates the store with the wizard's defaults, indexes the
agent memory files ``mm init`` would offer (or writes one first note), connects
every coding agent it finds, and ends with a real search. Every step checks
what is there first, so running it again repairs what is missing and changes
nothing else. ``--undo`` takes its entries out of the agents' MCP files and prints
the command for each agent it connected through that agent's own CLI.

``mm init`` stays the place to choose: settings are only ever written here when
there are none.
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

import click

from memtomem._runtime_paths import scrub_text
from memtomem.cli import _agent_connect, _model_check
from memtomem.cli._errors import raise_cli_error
from memtomem.cli._setup_state import read_setup_state, update_setup_state

if TYPE_CHECKING:
    from memtomem.config import EmbeddingConfig, IndexingConfig

SETUP_EPILOG = """\
Examples:

\b
  mm setup                    # store, memories, agents, check
  mm setup --preset minimal   # keyword search, no model download
  mm setup --undo             # remove its entries from agent settings
"""


@click.command("setup", epilog=SETUP_EPILOG)
@click.option(
    "--preset",
    type=click.Choice(["minimal", "english"]),
    default=None,
    help=(
        "Search setup for a new store: english (keyword and semantic search; downloads a "
        "model of about 490 MB) or minimal (keyword search). Default: english when the onnx "
        "extra is installed, otherwise minimal. An existing store keeps its settings."
    ),
)
@click.option("--memory-dir", default=None, help="Notes directory for a new store.")
@click.option(
    "--agents/--no-agents",
    "with_agents",
    default=True,
    help="Connect the coding agents found on this machine.",
)
@click.option(
    "--undo",
    "undo_changes",
    is_flag=True,
    help=(
        "Remove the memtomem entry mm setup added to an agent's settings file. For an agent "
        "it connected through that agent's own command, print the command for you to run. "
        "Memories and settings are kept."
    ),
)
def setup(
    preset: str | None, memory_dir: str | None, with_agents: bool, undo_changes: bool
) -> None:
    """Set up memtomem without questions, connect your agents, and check it works."""
    if undo_changes:
        if preset or memory_dir or not with_agents:
            raise click.UsageError("--undo cannot be combined with other options.")
        _undo()
        return
    # Its own lines say what happened; per-file log records would bury them.
    logger = logging.getLogger("memtomem")
    level = logger.level
    logger.setLevel(logging.ERROR)
    try:
        _set_up(preset, memory_dir, with_agents)
    except (click.ClickException, click.exceptions.Exit, click.Abort):
        raise
    except Exception as exc:
        raise_cli_error(exc)
    finally:
        logger.setLevel(level)


def _set_up(preset: str | None, memory_dir: str | None, with_agents: bool) -> None:
    click.secho("memtomem setup", fg="cyan", bold=True)
    if _configured():
        if preset or memory_dir:
            click.echo("Store: already set up, so --preset and --memory-dir were not applied.")
        else:
            click.echo("Store: already set up.")
        _finish_pending_model()
    else:
        _create_store(preset, memory_dir)
    _model_check.hide_download_bars()
    _seed_empty_store()

    statuses: set[str] = set()
    if with_agents:
        click.echo("Agents:")
        statuses = _connect_agents()

    found = asyncio.run(_search_a_stored_memory())
    if found is None:
        click.secho("Check: a search found no memory in the store.", fg="red")
        click.echo("  Run `mm doctor` to see why, then `mm setup` again.")
        raise click.exceptions.Exit(1)
    query, source, text = found
    click.secho(f'Check: searched for "{scrub_text(query)}" and found:', fg="green")
    click.echo(f"  {scrub_text(text)}")
    click.echo(f"  ({scrub_text(source)})")
    if statuses & {"connected", "already"}:
        click.echo("Start a new session in your agent to use memtomem.")
    elif statuses == {"missing"}:
        click.echo("No coding agent was found. After installing one, run `mm setup` again.")
    if "failed" in statuses:
        click.echo("Agents marked failed are not connected; the store works without them.")


# ── The store ─────────────────────────────────────────────────────────


#: Variables that say which store to use, or how it is embedded.
_STORE_ENV = tuple(
    f"MEMTOMEM_{setting}" for setting in ("STORAGE", "INDEXING__MEMORY_DIRS", "EMBEDDING")
)


def _config_path() -> Path:
    return Path.home() / ".memtomem" / "config.json"


def _configured() -> bool:
    """Whether settings exist; refuse the ones a new ``config.json`` would replace."""
    if _config_path().exists():
        return True
    fragments = _config_path().parent / "config.d"
    in_fragments = fragments.is_dir() and any(fragments.glob("*.json"))
    if in_fragments or any(name.upper().startswith(_STORE_ENV) for name in os.environ):
        raise click.ClickException(
            "memtomem is configured by config.d fragments or MEMTOMEM_* variables, without a "
            "config.json. Writing one here would replace those settings, so nothing was "
            "changed. Run `mm config show` to see them and `mm init` to write a config.json "
            "you choose."
        )
    return False


def _create_store(preset: str | None, memory_dir: str | None) -> None:
    from memtomem.cli.init_cmd import set_up_with_defaults

    home = _config_path().parent
    if (home / "memtomem.db").exists():
        # An agent's plugin has been using the built-in defaults: keep its store
        # as it is, notes directory and keyword search included.
        preset = preset or "minimal"
        memory_dir = memory_dir or "~/.memtomem/memories"
    if preset is None:
        preset = "english" if importlib.util.find_spec("fastembed") else "minimal"
    elif preset == "english" and not importlib.util.find_spec("fastembed"):
        raise click.ClickException(
            "The english preset needs the onnx extra. Install it with "
            "`uv tool install --python 3.12 'memtomem[all]'`, or use --preset minimal."
        )
    state = set_up_with_defaults(preset, memory_dir or "~/memories")
    kind = "keyword search" if state["provider"] == "none" else "keyword and semantic search"
    click.echo(f"Store: created, with {kind}.")
    click.echo(f"  Notes: {scrub_text(str(state['memory_dir']))}")
    if state["provider_dirs"]:
        click.echo(f"  Agent memory folders found: {len(state['provider_dirs'])}")


def _open_components() -> Any:
    from memtomem.cli._bootstrap import cli_components

    return cli_components()


def _index(paths: list[Path], *, force: bool = False) -> dict[str, Any]:
    from memtomem.cli._index_progress import run_with_progress

    agg = asyncio.run(run_with_progress(paths, label="  Indexing", force=force))
    if agg["bar_rendered"]:
        click.echo()
    return agg


def _seed_empty_store() -> None:
    """Index what is there, or one first note, when the store holds nothing."""

    async def _read() -> tuple[int, IndexingConfig]:
        async with _open_components() as comp:
            return (await comp.storage.get_stats())["total_chunks"], comp.config.indexing

    chunks, indexing = asyncio.run(_read())
    if chunks:
        click.echo(f"Memories: {chunks} chunks already indexed.")
        return
    roots = [Path(path).expanduser() for path in indexing.all_index_roots()]
    existing = [root for root in roots if root.exists()]
    if existing:
        try:
            agg = _index(existing)
        except KeyboardInterrupt:
            raise click.Abort() from None
        if agg["blocked"]:
            click.echo(
                f"  {agg['blocked']} file(s) look like they hold a secret and were not indexed."
            )
        if agg["errors"]:
            click.echo(f"  {len(agg['errors'])} file(s) could not be indexed: {agg['errors'][0]}")
        if agg["indexed"]:
            click.echo(f"Memories: indexed {agg['total_files']} files ({agg['indexed']} chunks).")
            return
    from memtomem.cli._first_note import write_first_note
    from memtomem.memory_scope import require_user_base

    notes = require_user_base(indexing.memory_dirs, indexing.project_memory_dirs)
    note = write_first_note(notes)
    if note is None:
        raise click.ClickException(f"No note could be written in {scrub_text(str(notes))}.")
    _index([note])
    click.echo(f"Memories: none found, so a first note was written: {scrub_text(str(note))}")


# ── Semantic search left off by an earlier setup ──────────────────────


def _finish_pending_model() -> None:
    """Turn on the model an earlier setup could not download, if it loads now.

    The store was stamped as holding no vectors, so resetting it to the model
    deletes nothing. That is checked on the store itself: with any other stamp
    this stops and leaves the choice to ``mm embedding-reset``. Each step is
    skipped when an interrupted run already did it, and the record goes last.
    """
    pending = read_setup_state().get("pending_model")
    if not isinstance(pending, dict):
        return
    from memtomem.cli.config_cmd import _fresh_effective_config

    model, dimension = str(pending.get("model")), int(pending.get("dimension") or 0)
    current = _fresh_effective_config().embedding
    if current.provider.lower() not in ("", "none") and current.model != model:
        update_setup_state(pending_model=None)  # Another model was chosen since.
        return
    if importlib.util.find_spec("fastembed") is None:
        click.secho(
            "Semantic search: still off, the onnx extra is not installed. Install it with "
            "`uv tool install --python 3.12 'memtomem[all]'`, then run `mm setup` again.",
            fg="yellow",
        )
        return
    if not _model_check.model_cached(model):
        click.echo(f"Semantic search: downloading the model {model}.")
    reason = _model_check.local_model_problem(model, dimension, download=True)
    if reason is not None:
        click.secho(f"Semantic search: still off, {reason}.", fg="yellow")
        return
    if current.provider.lower() in ("", "none"):
        from memtomem.cli.init_cmd import save_embedding_identity

        # The store first: settings that name a model the store refuses would
        # stop every write.
        switched = save_embedding_identity(
            "onnx",
            model,
            dimension,
            accepted=lambda embedding: asyncio.run(_stamp_vectorless_store(embedding)),
        )
    else:
        switched = asyncio.run(_stamp_vectorless_store(current))
    if not switched:
        click.secho(
            "Semantic search: still off. The store already records another model; "
            "run `mm embedding-reset --mode status`.",
            fg="yellow",
        )
        return
    agg = _index(asyncio.run(_indexed_roots()), force=True)
    total, with_vectors = asyncio.run(_vector_coverage(model))
    if agg["errors"] or with_vectors < total:
        click.secho(
            f"Semantic search: covers {with_vectors} of {total} chunks so far. "
            "Run `mm setup` again to finish.",
            fg="yellow",
        )
        return
    update_setup_state(pending_model=None)
    click.echo("Semantic search: on. Restart your agents so their servers use it.")


async def _stamp_vectorless_store(embedding: EmbeddingConfig) -> bool:
    """Record *embedding* on a store that is stamped as holding no vectors, and holds none."""
    from memtomem.cli.config_cmd import _fresh_effective_config
    from memtomem.config import embedding_policy_fingerprint
    from memtomem.storage.sqlite_backend import SqliteBackend

    cfg = _fresh_effective_config()
    policy_fingerprint = embedding_policy_fingerprint(embedding)
    storage = SqliteBackend(
        cfg.storage,
        dimension=embedding.dimension,
        embedding_provider=embedding.provider,
        embedding_model=embedding.model,
        embedding_policy_fingerprint=policy_fingerprint,
        embedding_max_sequence_tokens=embedding.max_sequence_tokens,
        strict_dim_check=False,
        fts_tokenizer=cfg.search.tokenizer,
    )
    await storage.initialize()
    try:
        if storage.embedding_mismatch is None:
            return True
        stored = await storage.read_embedding_stamp_fresh()
        if stored["dimension"] != 0:
            return False
        return await storage.restamp_vectorless_store(
            stored,
            chunks_allowed=True,
            dimension=embedding.dimension,
            provider=embedding.provider,
            model=embedding.model,
            policy_fingerprint=policy_fingerprint,
            max_sequence_tokens=embedding.max_sequence_tokens,
        )
    finally:
        await storage.close()


async def _vector_coverage(model: str) -> tuple[int, int]:
    """Chunks in the store, and those semantic search with *model* can find."""
    async with _open_components() as comp:
        coverage = await comp.storage.get_dense_coverage()
        usable = comp.config.embedding.model == model and comp.embedding_broken is None
    return coverage["total"], coverage["with_dense"] if usable else 0


async def _indexed_roots() -> list[Path]:
    """The memory directories, and every other file the store holds chunks of."""
    async with _open_components() as comp:
        roots = [Path(p).expanduser() for p in comp.config.indexing.all_index_roots()]
        roots = [root for root in dict.fromkeys(roots) if root.exists()]
        resolved = [root.resolve() for root in roots]
        sources = await comp.storage.get_all_source_files()
    outside = sorted(
        source
        for source in sources
        if source.is_file() and not any(source.is_relative_to(root) for root in resolved)
    )
    return [*roots, *outside]


# ── Agents ────────────────────────────────────────────────────────────


def _connect_agents() -> set[str]:
    """Connect each agent, print a line for it, and return the statuses seen."""
    records = read_setup_state().get("agents")
    records = dict(records) if isinstance(records, dict) else {}
    width = max(len(agent.label) for agent in _agent_connect.AGENTS)
    statuses: set[str] = set()
    for agent in _agent_connect.AGENTS:
        outcome = _agent_connect.connect(agent)
        text, colour = {
            "connected": ("connected", "green"),
            "already": ("already connected", "green"),
            "missing": ("not installed", None),
            "failed": ("failed", "red"),
        }[outcome.status]
        line = f"  {agent.label:<{width}}  {click.style(text, fg=colour)}"
        if outcome.detail:
            line += f": {outcome.detail}."
        click.echo(line)
        statuses.add(outcome.status)
        if outcome.undo is not None:
            records[agent.key] = outcome.undo
            # After each agent: an interrupted run can still be undone.
            update_setup_state(agents=records)
    if _uses_korean_tokenizer():
        click.echo(
            "  This store uses the Korean tokenizer, which the agent plugins' servers lack. See "
            "https://github.com/memtomem/memtomem/blob/main/docs/guides/korean-keyword-search.md"
        )
    return statuses


def _uses_korean_tokenizer() -> bool:
    from memtomem.cli.config_cmd import _fresh_effective_config

    return _fresh_effective_config().search.tokenizer == "kiwipiepy"


def _undo() -> None:
    records = read_setup_state().get("agents")
    if not isinstance(records, dict) or not records:
        click.echo("Nothing to undo: mm setup has no agent connection on record.")
        return
    labels = {agent.key: agent.label for agent in _agent_connect.AGENTS}
    commands: dict[str, str] = {}
    failed: dict[str, Any] = {}
    for key, record in records.items():
        label = labels.get(key, key)
        if command := _agent_connect.UNDO_COMMANDS.get(str(record.get("kind"))):
            commands[label] = command
            continue
        done, text = _agent_connect.undo(record)
        click.secho(f"  {label}: {text}.", fg=None if done else "red")
        if not done:
            failed[key] = record
    if commands:
        click.echo("These agents keep memtomem until you run their own command (skip any you ran):")
        for label, command in commands.items():
            click.echo(f"  {label}: {command}")
    # The commands stay on record, so that running this again shows them again.
    kept = {key: r for key, r in records.items() if r.get("kind") in _agent_connect.UNDO_COMMANDS}
    update_setup_state(agents={**kept, **failed} or None)
    click.echo("Your memories and settings were kept. `mm uninstall` removes them.")
    if failed:
        raise click.exceptions.Exit(1)


# ── The check ─────────────────────────────────────────────────────────


async def _search_a_stored_memory() -> tuple[str, str, str] | None:
    """Search for the opening words of a stored memory: query, source, first line."""
    from memtomem.runtime.project_context import _resolve_project_context_root

    async with _open_components() as comp:
        project = _resolve_project_context_root(comp)
        chunks = await comp.storage.recall_chunks(limit=20, project_context_root=project)
        for chunk in chunks:
            query = _opening_words(chunk.content)
            if not query:
                continue
            results, _stats = await comp.search_pipeline.search(
                query, top_k=3, record=False, project_context_root=project
            )
            if results:
                top = results[0].chunk
                return query, str(top.metadata.source_file), _first_line(top.content)
    return None


def _prose_lines(content: str) -> list[str]:
    """The lines a person wrote, without markup and, where there is more, frontmatter."""
    lines = [line.strip().lstrip("#").strip() for line in content.splitlines()]
    lines = [line for line in lines if line and not line.startswith((">", "---", "```"))]
    return [line for line in lines if not re.match(r"[\w-]+:(\s|$)", line)] or lines


def _opening_words(content: str, count: int = 5) -> str:
    for line in _prose_lines(content):
        words = [word for word in line.split() if any(ch.isalnum() for ch in word)]
        if words:
            return " ".join(words[:count])
    return ""


def _first_line(content: str, width: int = 100) -> str:
    lines = _prose_lines(content)
    text = " ".join(lines[:2]) if lines else content.strip()
    return text if len(text) <= width else text[: width - 3].rstrip() + "..."
