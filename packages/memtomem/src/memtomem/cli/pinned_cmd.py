"""CLI for file-backed Pinned Context blocks."""

from __future__ import annotations

import asyncio
import json
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import get_args

import click

from memtomem.config import TargetScope

_SCOPES = list(get_args(TargetScope))
_AGENT_ID_OPTION = click.option(
    "--agent-id",
    "--agent",
    "-a",
    "agent_id",
    default=None,
    help="Agent identifier",
)


# See the note on ``SEARCH_EPILOG`` in ``cli/search.py`` for why ``\b`` is
# load-bearing here.
PINNED_EPILOG = """\
set takes exactly one of --content or --file. -a NAME stores a block for one
agent; list and compose with -a draw on that agent's blocks and the general
ones, and on a shared id the agent's block wins.

Examples:

\b
  mm pinned set style --content "Prefer uv over pip."
  mm pinned set review-rules --file review.md --priority 10
  mm pinned set release --content "Freeze on Fridays." -a planner
  mm pinned list -a planner
  mm pinned compose "release checklist" -a planner --top-k 5
"""


@click.group("pinned", epilog=PINNED_EPILOG)
def pinned() -> None:
    """Manage durable context included before retrieved memories."""


@asynccontextmanager
async def _store_context():
    from memtomem.cli._bootstrap import cli_components
    from memtomem.pinned import PinnedContextStore
    from memtomem.server.tools.search import _resolve_project_context_root

    async with AsyncExitStack() as stack:
        comp = await stack.enter_async_context(cli_components())
        store = PinnedContextStore(comp.config, project_root=_resolve_project_context_root(comp))
        yield comp, store


@pinned.command("list")
@_AGENT_ID_OPTION
@click.option("--json", "as_json", is_flag=True, help="Print the effective blocks as a JSON array.")
def list_blocks(agent_id: str | None, as_json: bool) -> None:
    """List effective blocks after agent and scope shadowing."""
    from memtomem.cli._errors import exit_json_failure, raise_cli_error

    try:
        asyncio.run(_list_blocks(agent_id, as_json))
    except Exception as e:
        if as_json:
            exit_json_failure(e, shape="error")
        raise_cli_error(e)


async def _list_blocks(agent_id: str | None, as_json: bool) -> None:
    async with _store_context() as (_, store):
        blocks = store.list(agent_id=agent_id)
        if as_json:
            click.echo(json.dumps([block.as_dict() for block in blocks], ensure_ascii=False))
            return
        if not blocks:
            click.echo(
                "No Pinned Context blocks found. "
                'Use `mm pinned set <block_id> --content "..."` to create one.'
            )
        for block in blocks:
            target = f" agent={block.agent_id}" if block.agent_id else ""
            click.echo(f"{block.block_id} [{block.scope}{target}] {block.description}")


@pinned.command("get")
@click.argument("block_id")
@click.option(
    "--scope",
    type=click.Choice(_SCOPES),
    default="user",
    help="Tier to read the block from (default: user); other tiers are not searched.",
)
@_AGENT_ID_OPTION
def get_block(block_id: str, scope: TargetScope, agent_id: str | None) -> None:
    """Print one block from an exact scope and agent location."""
    from memtomem.cli._errors import raise_cli_error

    try:
        asyncio.run(_get_block(block_id, scope, agent_id))
    except Exception as e:
        raise_cli_error(e)


async def _get_block(block_id: str, scope: TargetScope, agent_id: str | None) -> None:
    async with _store_context() as (_, store):
        block = store.get(block_id, scope=scope, agent_id=agent_id)
        if block is None:
            raise click.ClickException("Pinned Context block not found")
        click.echo(block.content)


@pinned.command("set")
@click.argument("block_id")
@click.option("--content", default=None, help="Block text; omit when using --file.")
@click.option(
    "--file",
    "content_file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="Read the block text from this file (UTF-8); use instead of --content.",
)
@click.option("--description", default="", help="Short description, shown by mm pinned list.")
@click.option(
    "--priority", type=int, default=0, help="Order among blocks: higher comes first (default: 0)."
)
@click.option(
    "--scope",
    type=click.Choice(_SCOPES),
    default="user",
    help="Tier to write the block to (default: user).",
)
@_AGENT_ID_OPTION
@click.option(
    "--confirm-project-shared",
    is_flag=True,
    help="Required with --scope project_shared, the tier meant to be committed to git.",
)
@click.option(
    "--force-unsafe",
    is_flag=True,
    help="Write the block even if the privacy scan finds a secret (audit logged); project_shared still refuses.",
)
def set_block(
    block_id: str,
    content: str | None,
    content_file: Path | None,
    description: str,
    priority: int,
    scope: TargetScope,
    agent_id: str | None,
    confirm_project_shared: bool,
    force_unsafe: bool,
) -> None:
    """Create or replace one Pinned Context block."""
    if (content is None) == (content_file is None):
        raise click.UsageError("Provide exactly one of --content or --file")
    if content is not None:
        body = content
    elif content_file is not None:
        try:
            body = content_file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            # ``exists``/``dir_okay`` above reject a missing path or a directory
            # before this runs; an unreadable or non-UTF-8 file still gets here.
            raise click.ClickException(f"Could not read {content_file}: {exc}") from exc
    else:  # guarded by the exactly-one check above
        raise click.UsageError("Provide exactly one of --content or --file")
    from memtomem.cli._errors import raise_cli_error

    try:
        asyncio.run(
            _set_block(
                block_id,
                body,
                description,
                priority,
                scope,
                agent_id,
                confirm_project_shared,
                force_unsafe,
            )
        )
    except Exception as e:
        raise_cli_error(e)


async def _set_block(
    block_id: str,
    content: str,
    description: str,
    priority: int,
    scope: TargetScope,
    agent_id: str | None,
    confirm_project_shared: bool,
    force_unsafe: bool,
) -> None:
    from memtomem.cli._errors import raise_cli_error
    from memtomem.errors import ConfigError

    async with _store_context() as (_, store):
        try:
            block = store.set(
                block_id,
                content,
                scope=scope,
                agent_id=agent_id,
                description=description,
                priority=priority,
                confirm_project_shared=confirm_project_shared,
                force_unsafe=force_unsafe,
                # The store carries Gate B for every caller, so the ADR-0011 §5
                # consent line has to be told which one this is (#2306).
                consent_surface="cli_pinned_set",
                consent_mechanism="flag",
            )
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
        except ConfigError as exc:
            raise_cli_error(exc)
        click.echo(block.source_path)


@pinned.command("delete")
@click.argument("block_id")
@click.option(
    "--scope",
    type=click.Choice(_SCOPES),
    default="user",
    help="Tier to delete the block from (default: user); other tiers are not searched.",
)
@_AGENT_ID_OPTION
@click.option(
    "--confirm-project-shared",
    is_flag=True,
    help="Required with --scope project_shared, the tier meant to be committed to git.",
)
def delete_block(
    block_id: str,
    scope: TargetScope,
    agent_id: str | None,
    confirm_project_shared: bool,
) -> None:
    """Delete one exact Pinned Context block."""
    from memtomem.cli._errors import raise_cli_error

    try:
        asyncio.run(_delete_block(block_id, scope, agent_id, confirm_project_shared))
    except Exception as e:
        raise_cli_error(e)


async def _delete_block(
    block_id: str,
    scope: TargetScope,
    agent_id: str | None,
    confirm_project_shared: bool,
) -> None:
    from memtomem.cli._errors import raise_cli_error
    from memtomem.errors import ConfigError

    async with _store_context() as (_, store):
        try:
            deleted = store.delete(
                block_id,
                scope=scope,
                agent_id=agent_id,
                confirm_project_shared=confirm_project_shared,
                consent_surface="cli_pinned_delete",
                consent_mechanism="flag",
            )
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
        except ConfigError as exc:
            raise_cli_error(exc)
        click.echo("Deleted." if deleted else "Not found.")


@pinned.command("compose")
@click.argument("query", required=False)
@_AGENT_ID_OPTION
@click.option(
    "--max-chars",
    type=click.IntRange(min=1),
    default=12_000,
    help="Character budget for the whole bundle (default: 12000); pinned blocks use at most 6000 of it.",
)
@click.option(
    "--top-k",
    type=click.IntRange(min=1),
    default=10,
    help="Maximum number of search results to retrieve for QUERY (default: 10).",
)
@click.option(
    "--no-rerank",
    "no_rerank",
    is_flag=True,
    default=False,
    help=(
        "Skip cross-encoder reranking for the retrieval leg (faster, lower "
        "precision; otherwise follows server config)."
    ),
)
def compose(
    query: str | None, agent_id: str | None, max_chars: int, top_k: int, no_rerank: bool
) -> None:
    """Emit a structured pinned-first context bundle as JSON."""
    from memtomem.cli._errors import exit_json_failure

    # JSON is the only output, so a handled failure answers in JSON too
    # (#2596); an unclassified one stays a plain error on stderr.
    try:
        asyncio.run(
            _compose(query, agent_id, max_chars, top_k, rerank=False if no_rerank else None)
        )
    except Exception as e:
        exit_json_failure(e, shape="error")


async def _compose(
    query: str | None,
    agent_id: str | None,
    max_chars: int,
    top_k: int,
    rerank: bool | None = None,
) -> None:
    from memtomem.pinned import ContextAssembler

    async with _store_context() as (comp, store):
        bundle = await ContextAssembler(store, comp.search_pipeline).compose(
            query, agent_id=agent_id, max_chars=max_chars, top_k=top_k, rerank=rerank
        )
        click.echo(json.dumps(bundle.as_dict(), ensure_ascii=False))
