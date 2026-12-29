"""CLI: ``mm why`` — the reason behind code, from memories and Git history."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import TYPE_CHECKING

import click

from memtomem.cli._errors import exit_json_failure, raise_cli_error

if TYPE_CHECKING:
    from memtomem.models import SearchResult

WHY_EPILOG = """\b
Examples:
  mm why "why does the loader read its settings first"
  mm why "what breaks if I drop the retry in fetch" --format context
"""


@click.command("why", epilog=WHY_EPILOG)
@click.argument("question")
@click.option(
    "--top-k",
    "-k",
    default=5,
    show_default=True,
    type=click.IntRange(1, 20),
    help="Number of memories.",
)
@click.option(
    "--namespace",
    "-n",
    default=None,
    help="Namespace filter for the memories, as in mm search.",
)
@click.option("--scope", default=None, help="Scope filter for the memories, as in mm search.")
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["text", "context", "json"]),
    default="text",
    show_default=True,
    help="text for reading, context (Markdown) to paste into a prompt, or json.",
)
@click.option(
    "--json", "as_json", is_flag=True, help="Print one JSON object (short for --format json)."
)
def why(
    question: str, top_k: int, namespace: str | None, scope: str | None, fmt: str, as_json: bool
) -> None:
    """Find out why something is the way it is, from memories and Git history.

    Searches your memories like mm search. Under them it quotes up to three commits whose
    messages match the question. Without memories, or before mm init, it answers from the
    history alone.

    Run it inside the repository. The history is searched on this computer without a model, and
    secrets in it are masked. The memories are searched as you configured mm search.
    """
    if as_json:
        fmt = "json"
    try:
        asyncio.run(_why(question, top_k, namespace, scope, fmt))
    except Exception as e:
        if fmt == "json":
            exit_json_failure(e, shape="error")
        raise_cli_error(e)


async def _why(
    question: str, top_k: int, namespace: str | None, scope: str | None, fmt: str
) -> None:
    from memtomem.history import why as service
    from memtomem.history.repository import find_repository
    from memtomem.cli import _bootstrap
    from memtomem.models import (
        InvalidNamespaceFilterError,
        InvalidScopeFilterError,
        NamespaceFilter,
        ScopeFilter,
    )
    from memtomem.runtime.project_context import _resolve_project_context_root
    from memtomem.services.search_service import run_search, validate_scope_vocabulary

    if not question.strip():
        raise click.ClickException("the question is empty.")
    try:
        NamespaceFilter.parse(namespace)
    except InvalidNamespaceFilterError as e:
        raise click.ClickException(f"invalid --namespace value '{namespace}': {e}") from None
    try:
        effective_scope = validate_scope_vocabulary(scope)
        ScopeFilter.parse(effective_scope)
    except InvalidScopeFilterError as e:
        raise click.ClickException(f"invalid --scope value '{scope}': {e}") from None

    results: list[SearchResult] = []
    tokenizer = "unicode61"
    if not _bootstrap._CONFIG_PATH.exists() and find_repository(Path.cwd()) is not None:
        # The history can still answer. Outside a repository the usual refusal follows.
        hints = ["memtomem is not set up, so only the Git history is searched"]
    else:
        async with _bootstrap.cli_components() as comp:
            tokenizer = comp.storage.fts_tokenizer_effective
            results, _, hints = await run_search(
                comp.search_pipeline,
                query=service.search_query(question, tokenizer),
                top_k=top_k,
                namespace=namespace,
                scope=effective_scope,
                project_context_root=_resolve_project_context_root(comp, scope=effective_scope),
                origin="cli",
            )
            # Read again: the search can fall back to another tokenizer.
            tokenizer = comp.storage.fts_tokenizer_effective
    # The store is closed by now: Git and a slow terminal must not hold it open.
    answer = service.explain(question, results, Path.cwd(), tokenizer=tokenizer, hints=hints)
    if fmt == "json":
        click.echo(json.dumps(service.as_payload(answer), indent=2, ensure_ascii=False))
        return
    for hint in answer.hints:
        click.secho(f"({hint})", fg="yellow", err=True)
    if not answer.found:
        click.secho("Nothing found. Try the names that the code uses.", fg="yellow", err=True)
    elif fmt == "context":
        click.echo(service.as_context(answer))
    else:
        click.echo(service.as_text(answer, bold=lambda text: click.style(text, bold=True)))
