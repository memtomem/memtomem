"""CLI: ``mm memory verify`` — is the code that memories cite still there? (ADR-0049)"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import click

from memtomem.cli._errors import exit_json_failure, raise_cli_error

VERIFY_EPILOG = """\b
Examples:
  mm memory verify
  mm memory verify --all --limit 200
  mm memory verify --tag-filter memory-update-item --json
  mm memory verify --exit-code   # exit 1 when a memory is stale, for CI or a hook
"""


@click.command("verify", epilog=VERIFY_EPILOG)
@click.option(
    "--limit",
    "-l",
    default=50,
    show_default=True,
    type=click.IntRange(1, 200),
    help="Newest memories to check.",
)
@click.option("--source-filter", "-s", default=None, help="Filter by memory file path.")
@click.option("--tag-filter", "-t", default=None, help="Comma-separated tags, matching ANY.")
@click.option("--namespace", "-n", default=None, help="Namespace filter.")
@click.option(
    "--scope",
    default=None,
    help="Scope filter (ADR-0011): single, comma list, or glob.",
)
@click.option(
    "--all",
    "show_all",
    is_flag=True,
    default=False,
    help="Also list memories and citations with nothing wrong.",
)
@click.option(
    "--exit-code",
    "exit_code",
    is_flag=True,
    default=False,
    help="Exit 1 when a memory is stale (gone, moved or symbol gone). `changed` does not count.",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Output the report as JSON.")
def memory_verify(
    limit: int,
    source_filter: str | None,
    tag_filter: str | None,
    namespace: str | None,
    scope: str | None,
    show_all: bool,
    exit_code: bool,
    as_json: bool,
) -> None:
    """Check whether the code your memories cite is still in this Git worktree.

    Reads file citations such as src/a.py, src/a.py:10-20 and src/a.py::name out
    of the newest memories and compares each with the commit the memory was
    written against. Run it inside the repository. It reports only: no memory,
    index or repository file is changed.
    """
    try:
        stale = asyncio.run(
            _verify(limit, source_filter, tag_filter, namespace, scope, show_all, as_json)
        )
    except Exception as e:
        if as_json:
            exit_json_failure(e, shape="error")
        raise_cli_error(e)
    if exit_code and stale:
        raise click.exceptions.Exit(1)


async def _verify(
    limit: int,
    source_filter: str | None,
    tag_filter: str | None,
    namespace: str | None,
    scope: str | None,
    show_all: bool,
    as_json: bool,
) -> int:
    from memtomem.cli import _bootstrap
    from memtomem.cli.memory_doctor_cmd import _load_config_read_only
    from memtomem.errors import ProjectWorktreesUnreadable
    from memtomem.models import InvalidScopeFilterError, NamespaceFilter, ScopeFilter
    from memtomem.runtime.project_context import (
        _reaches_project_tier,
        _resolve_project_context_from_dirs,
    )
    from memtomem.services.code_verification import format_report, report_payload, verify_code
    from memtomem.services.search_service import validate_scope_vocabulary
    from memtomem.storage.read_only import open_store_read_only
    from memtomem.tools.code_refs import MAX_SECONDS, CodeVerifier, GitCheckError

    if not _bootstrap._CONFIG_PATH.exists():
        raise click.ClickException("memtomem is not configured. Run 'mm init' to set up.")
    try:
        effective_scope = validate_scope_vocabulary(scope)
        scope_filter = ScopeFilter.parse(effective_scope)
    except InvalidScopeFilterError as e:
        raise click.ClickException(f"invalid --scope value '{scope}': {e}") from None

    # Not ``cli_components``: that may migrate the config and create or upgrade the store.
    config = _load_config_read_only()
    cwd = Path.cwd()
    project_dirs = config.indexing.project_memory_dirs
    max_seconds = MAX_SECONDS
    try:
        try:
            context = _resolve_project_context_from_dirs(
                project_dirs, anchor=cwd, scope=effective_scope, strict_worktrees=True
            )
        except ProjectWorktreesUnreadable:
            # Whose worktree this is cannot be told (ADR-0050 D3, D5), and git's
            # answer below would pick one anyway. A project scope is refused as
            # it is everywhere; without one the run has no project.
            if _reaches_project_tier(effective_scope):
                raise
            context = None
        else:
            # The lookup does not reach a project in a subdirectory of its
            # repository from a linked worktree (ADR-0050 D1, D4). Git names the
            # main worktree, and containment is judged at the same place there.
            verifier = CodeVerifier(cwd)
            main = verifier.main_worktree_dir()
            if main is not None:
                # No ``scope``: with one, a place that only this worktree has
                # would be refused. ``None`` is refused below.
                there = _resolve_project_context_from_dirs(
                    project_dirs, anchor=main, link_worktrees=False
                )
                # Only a project inside the one already found is a better
                # answer, and never than one registered in this worktree.
                if context is None or (
                    there is not None
                    and context in there.parents
                    and not context.is_relative_to(verifier.top.resolve())
                ):
                    context = there
            max_seconds = verifier.seconds_left()
    except GitCheckError as e:
        raise click.ClickException(f"nothing was checked: {e}") from None
    if context is None and _reaches_project_tier(effective_scope):
        # Without a context the filter would admit every project's memories.
        raise click.ClickException(
            "this directory is in no registered project, so --scope can only be 'user' here."
        )

    async with open_store_read_only(config.storage) as storage:
        try:
            report = await verify_code(
                storage,
                # The worktree the user is in, which in a linked worktree is not
                # the registered project root.
                cwd,
                project_context_root=context,
                source_filter=source_filter,
                tag_filter=tag_filter,
                namespace_filter=NamespaceFilter.parse(
                    namespace,
                    system_prefixes=tuple(config.search.system_namespace_prefixes),
                ),
                scope_filter=scope_filter,
                limit=limit,
                max_seconds=max_seconds,
            )
        except GitCheckError as e:
            raise click.ClickException(f"nothing was checked: {e}") from None
    if as_json:
        click.echo(json.dumps(report_payload(report, show_all=show_all), ensure_ascii=False))
    else:
        click.echo(format_report(report, show_all=show_all))
    return report.stale
