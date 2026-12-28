"""CLI: mm shell — interactive REPL for memtomem."""

from __future__ import annotations

import asyncio
import shlex

import click

from memtomem._display import chunk_preview, escaped
from memtomem.tools.temporal import format_source_name


@click.command()
def shell() -> None:
    """Interactive memory shell — search, add, recall, and browse."""
    try:
        asyncio.run(_shell_loop())
    except (KeyboardInterrupt, EOFError):
        click.echo("\nBye!")


async def _shell_loop() -> None:
    from memtomem.cli._bootstrap import cli_components

    click.secho("memtomem shell", fg="cyan", bold=True)
    click.secho("Commands: search, ask, add, recall, tags, stats, help, quit", fg="bright_black")
    click.echo()

    async with cli_components() as comp:
        while True:
            try:
                raw = click.prompt(
                    click.style("mm", fg="green"),
                    prompt_suffix="> ",
                    default="",
                    show_default=False,
                )
            except (KeyboardInterrupt, EOFError):
                click.echo("\nBye!")
                return

            line = raw.strip()
            if not line:
                continue

            try:
                parts = shlex.split(line)
            except ValueError:
                parts = line.split()

            cmd = parts[0].lower()
            args = parts[1:]

            if cmd in ("quit", "exit", "q"):
                click.echo("Bye!")
                return
            elif cmd == "help":
                _show_help()
                continue

            try:
                if cmd in ("search", "s"):
                    await _cmd_search(comp, args)
                elif cmd == "ask":
                    await _cmd_ask(comp, args)
                elif cmd == "add":
                    await _cmd_add(comp, args)
                elif cmd in ("recall", "r"):
                    await _cmd_recall(comp, args)
                elif cmd == "tags":
                    await _cmd_tags(comp)
                elif cmd in ("stats", "status"):
                    await _cmd_stats(comp)
                elif cmd in ("index", "idx"):
                    await _cmd_index(comp, args)
                else:
                    # Treat as implicit search
                    await _cmd_search(comp, parts)
            except Exception as exc:
                click.secho(f"Error: {exc}", fg="red")


def _show_help() -> None:
    click.secho("Commands:", fg="cyan")
    click.echo("  search <query>        Search memories (alias: s)")
    click.echo("  ask <question>        Q&A grounded in memories")
    click.echo("  add <content>         Add a memory")
    click.echo("  recall [--days N]     Recall recent memories")
    click.echo("  tags                  List tags with counts")
    click.echo("  stats                 Show index statistics")
    click.echo("  index [path]          Index a directory")
    click.echo("  help                  Show this help")
    click.echo("  quit                  Exit shell (alias: q, exit)")
    click.echo()
    click.secho("Tip: type anything without a command to search.", fg="bright_black")


def _echo_dense_degraded_hint(stats: object) -> None:
    """Print the dense-degradation notice when an embedding mismatch suppressed dense search."""
    if getattr(stats, "dense_suppressed_mismatch", False) is not True:
        return
    from memtomem.services.search_service import dense_degraded_hint

    detail = getattr(stats, "mismatch_detail", None)
    click.secho(
        f"({dense_degraded_hint(detail if isinstance(detail, dict) else None)})", fg="yellow"
    )


async def _cmd_search(comp, args: list[str]) -> None:
    if not args:
        click.secho("Usage: search <query>", fg="yellow")
        return

    query = " ".join(args)
    # ADR-0011 PR-D round 9: thread project context so the always-on
    # scope filter sees the same boundary the rest of the read surface
    # does. Without this, an interactive shell session inside a
    # registered project silently loses project_shared / project_local
    # rows on every search.
    from memtomem.server.tools.search import _resolve_project_context_root

    project_context_root = _resolve_project_context_root(comp)
    results, stats = await comp.search_pipeline.search(
        query, top_k=10, project_context_root=project_context_root, origin="shell"
    )

    if not results:
        click.secho("No results found.", fg="yellow")
        _echo_dense_degraded_hint(stats)
        return

    for r in results:
        src = escaped(str(r.chunk.metadata.source_file))
        if len(src) > 35:
            src = "..." + src[-32:]
        heading = (
            " > ".join(r.chunk.metadata.heading_hierarchy)
            if r.chunk.metadata.heading_hierarchy
            else ""
        )
        label = escaped(heading) or src
        snippet = chunk_preview(r.chunk.content, 100)

        click.echo(
            f"  {click.style(f'[{r.rank}]', fg='cyan')} {click.style(f'{r.score:.3f}', fg='bright_black')} {label}"
        )
        click.echo(f"      {snippet}")

    dense_note = (
        " (suppressed: embedding mismatch)"
        if getattr(stats, "dense_suppressed_mismatch", False) is True
        else ""
    )
    click.echo(
        f"\n  {stats.final_total} results "
        f"({stats.bm25_candidates} BM25 + {stats.dense_candidates} dense{dense_note})"
    )
    _echo_dense_degraded_hint(stats)


async def _cmd_ask(comp, args: list[str]) -> None:
    if not args:
        click.secho("Usage: ask <question>", fg="yellow")
        return

    question = " ".join(args)
    # ADR-0011 PR-D round 9: same project-context threading as
    # ``_cmd_search`` — interactive ``ask`` must see project tier rows
    # when run inside a registered project.
    from memtomem.server.tools.search import _resolve_project_context_root

    project_context_root = _resolve_project_context_root(comp)
    results, stats = await comp.search_pipeline.search(
        question, top_k=5, project_context_root=project_context_root, origin="shell"
    )

    if not results:
        click.secho("No relevant memories found.", fg="yellow")
        _echo_dense_degraded_hint(stats)
        return

    click.secho(f"\nQuestion: {question}", fg="cyan", bold=True)
    click.echo()

    for r in results:
        heading = (
            " > ".join(r.chunk.metadata.heading_hierarchy)
            if r.chunk.metadata.heading_hierarchy
            else ""
        )
        source = format_source_name(r.chunk.metadata.source_file)
        label = heading or source

        click.echo(f"  {click.style(f'[{r.rank}]', fg='green')} {label} ({r.score:.2f})")
        # Show full content for top 3, truncated for rest
        content = r.chunk.content.strip()
        if r.rank > 3:
            content = content[:200] + "..." if len(content) > 200 else content
        for line in content.split("\n")[:8]:
            click.echo(f"      {line}")
        click.echo()

    click.secho("Answer based on the context above.", fg="bright_black")
    _echo_dense_degraded_hint(stats)


async def _cmd_add(comp, args: list[str]) -> None:
    if not args:
        click.secho("Usage: add <content>", fg="yellow")
        click.echo("  Or type 'add' and enter multi-line content (Ctrl+D to finish)")
        return

    content = " ".join(args)

    from datetime import datetime, timezone

    from memtomem import privacy
    from memtomem.tools.memory_writer import (
        append_entry,
        entry_guard_text,
        entry_open_fence,
        open_fence_refusal,
    )

    # An entry that leaves a fence open makes every later entry in the day file
    # code inside it (#3618).
    fence = entry_open_fence(content)
    if fence is not None:
        click.secho(open_fence_refusal(fence), fg="red")
        return

    # Interactive shell has no inline ``--force-unsafe`` syntax; on a
    # hit the user is told to retry via ``mm add --force-unsafe`` so
    # the bypass remains an explicit, audit-logged action. The guard reads
    # the entry as written, like every other appender.
    guard = privacy.enforce_write_guard(entry_guard_text(content), surface="cli_shell_add")
    if guard.decision == "blocked":
        click.secho(
            f"Content matches {len(guard.hits)} privacy pattern(s); write rejected. "
            "Retry via `mm add --force-unsafe '<content>'` to bypass (audit-logged).",
            fg="red",
        )
        return

    from memtomem.errors import ConfigError
    from memtomem.memory_scope import MemoryScopeError, require_user_base, resolve_scope_target

    # The shell's ``add`` takes no ``--scope``, so its destination must be
    # the user tier or nothing: an overlapping config would otherwise make
    # it write into the git-tracked tier with neither ADR-0011 §5 gate
    # (#2322). Also covers the empty-``memory_dirs`` refusal (#1768).
    try:
        base = require_user_base(
            comp.config.indexing.memory_dirs, comp.config.indexing.project_memory_dirs
        )
    except ConfigError as exc:
        click.secho(str(exc), fg="red")
        return
    date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    # Judged where it resolves, for the same reason (#2807): a link at the day
    # file must not carry the write out of the user tier.
    try:
        target = resolve_scope_target(
            base,
            f"{date_str}.md",
            scope="user",
            project_memory_dirs=comp.config.indexing.project_memory_dirs,
        )
    except MemoryScopeError as exc:
        click.secho(str(exc), fg="red")
        return
    # #2488: an excluded target would take the append and re-index to zeroed
    # stats, reporting "0 chunks indexed" for an entry search never sees.
    if comp.index_engine.is_excluded(target):
        from memtomem.source_provenance import EXCLUDED_TARGET_DETAIL

        click.secho(EXCLUDED_TARGET_DETAIL, fg="red")
        return
    if comp.index_engine.is_read_only_source(target):
        from memtomem.source_provenance import READ_ONLY_TARGET_DETAIL

        click.secho(READ_ONLY_TARGET_DETAIL, fg="red")
        return

    from memtomem.context._atomic import (
        _CRUD_SIDECAR_LOCK_BUDGET_S,
        AppendLockError,
        async_writable_memory_file_lock,
    )
    from memtomem.indexing.engine import PrivacyRejection
    from memtomem.tools.memory_mutation import (
        append_warning,
        preflight_refusal,
        refuse_changed_append,
    )
    from memtomem.source_provenance import AppendRefusedError
    from memtomem.tools.memory_writer import SourceChangedError

    # Held across the preflight, the append and the re-index, like every other
    # memory write: the preflight's answer is about the file as it stands, and
    # only the lock keeps it standing until the re-index reads it.
    try:
        async with async_writable_memory_file_lock(
            target, resolved_append=True, timeout=_CRUD_SIDECAR_LOCK_BUDGET_S
        ):
            refusal, judged = await preflight_refusal(
                comp.index_engine, target, op="add", needs_valve=False, surface="shell"
            )
            if refusal is not None:
                comp.search_pipeline.invalidate_cache()
                click.secho(refusal.removeprefix("Error: "), fg="red")
                return
            try:
                appended = append_entry(target, content, judged=judged)
            except SourceChangedError:
                refusal = await refuse_changed_append(comp.index_engine, target, judged, op="add")
                comp.search_pipeline.invalidate_cache()
                click.secho(refusal.removeprefix("Error: "), fg="red")
                return
            except AppendRefusedError as exc:
                # Nothing was written, and the file is the one judged (#3916, #3985).
                click.secho(str(exc), fg="red")
                return
            try:
                stats = await comp.index_engine.index_file(
                    target, ingress_guarded=True, lock_held=True, written_source=appended.source
                )
            except PrivacyRejection as exc:
                comp.search_pipeline.invalidate_cache()
                click.secho(
                    exc.mutation_detail("add", outcome="appended", surface="shell").removeprefix(
                        "Error: "
                    ),
                    fg="red",
                )
                return
    except AppendLockError as exc:
        click.secho(str(exc), fg="red")
        return
    except TimeoutError:
        click.secho(f"{target.name} is locked by another writer; retry.", fg="red")
        return
    # #2141: unlike one-shot ``mm add``, the shell keeps one process — and one
    # warmed search cache — alive across commands.
    if stats.mutated:
        comp.search_pipeline.invalidate_cache()

    click.secho(f"Added to {target.name} ({stats.indexed_chunks} chunks indexed)", fg="green")
    # Excluded or relinked while the entry was appended, or already open-fenced (#3632).
    warning = append_warning(stats, judged, appended)
    if warning is not None:
        click.secho(warning, fg="yellow")


async def _cmd_recall(comp, args: list[str]) -> None:
    from datetime import datetime, timedelta, timezone

    days = 7
    for i, a in enumerate(args):
        if a == "--days" and i + 1 < len(args):
            try:
                days = int(args[i + 1])
            except ValueError:
                pass

    since = datetime.now(timezone.utc) - timedelta(days=days)
    # ADR-0011 PR-D round 9: thread project context onto the always-on
    # scope filter — interactive ``recall`` in a registered project
    # cwd should surface project_shared / project_local rows alongside
    # user-tier ones, matching the contract ``mm mem recall`` honours.
    from memtomem.models import NamespaceFilter
    from memtomem.server.tools.search import _resolve_project_context_root

    project_context_root = _resolve_project_context_root(comp)
    # The namespaces ``mm recall`` shows with no ``--namespace``: system ones
    # (``archive:*``, ``agent-runtime:*``) stay hidden (#3117). ``mm recall
    # --namespace`` is the way to read them.
    chunks = await comp.storage.recall_chunks(
        since=since,
        limit=20,
        namespace_filter=NamespaceFilter.parse(
            None, system_prefixes=tuple(comp.config.search.system_namespace_prefixes)
        ),
        project_context_root=project_context_root,
    )

    if not chunks:
        click.secho(f"No memories in the last {days} days.", fg="yellow")
        return

    click.secho(f"Recent memories (last {days} days):", fg="cyan")
    for c in chunks:
        src = escaped(format_source_name(c.metadata.source_file))
        snippet = chunk_preview(c.content, 80)
        click.echo(f"  {click.style(src, fg='bright_black')} {snippet}")


async def _cmd_tags(comp) -> None:
    from memtomem.server.tools.search import _resolve_project_context_root

    project_context_root = _resolve_project_context_root(comp)
    tag_counts = await comp.storage.get_tag_counts(project_context_root=project_context_root)
    if not tag_counts:
        click.secho("No tags found.", fg="yellow")
        return

    click.secho("Tags:", fg="cyan")
    for tag, count in tag_counts[:30]:
        bar = "#" * min(count, 20)
        click.echo(f"  {tag:<25} {count:>4}  {click.style(bar, fg='green')}")


async def _cmd_stats(comp) -> None:
    stats = await comp.storage.get_stats()
    click.secho("Index Statistics:", fg="cyan")
    click.echo(f"  Stored chunks:     {stats['total_chunks']}")
    click.echo(f"  Stored sources:    {stats['total_sources']}")

    from memtomem.server.tools.search import _resolve_project_context_root

    project_context_root = _resolve_project_context_root(comp)
    tag_counts = await comp.storage.get_tag_counts(project_context_root=project_context_root)
    click.echo(f"  Tags:              {len(tag_counts)}")

    namespaces = await comp.storage.list_listed_namespaces()
    click.echo(f"  Listed namespaces: {len(namespaces)}")


async def _cmd_index(comp, args: list[str]) -> None:
    from pathlib import Path

    if args:
        path = Path(args[0]).expanduser().resolve()
    else:
        if not comp.config.indexing.memory_dirs:
            from memtomem.memory_scope import EMPTY_MEMORY_DIRS_ERROR

            click.secho(EMPTY_MEMORY_DIRS_ERROR, fg="red")
            return
        path = Path(comp.config.indexing.memory_dirs[0]).expanduser().resolve()

    if not path.exists():
        click.secho(f"Path not found: {path}", fg="red")
        return

    click.echo(f"Indexing {path}...")
    from memtomem.errors import RetryableError

    try:
        stats = await comp.index_engine.index_path(path, recursive=True)
    except RetryableError as exc:
        # The engine's pre-write namespace prepass (issue #2005) raises rather
        # than returning per-file errors, so this never reaches the
        # ``print_index_errors`` reporter below. Label it here with the same
        # wording, otherwise the one failure class the retryable split exists
        # to name is the one class the shell reports as a flat error.
        click.secho(f"  ERROR (retryable): {exc}", fg="yellow")
        click.secho(
            f"  → run `mm index {path}` outside the shell once the chunk store is reachable.",
            fg="yellow",
        )
        return
    if stats.mutated:
        comp.search_pipeline.invalidate_cache()
    click.secho(
        f"Done: {stats.total_files} files, {stats.indexed_chunks} chunks ({stats.duration_ms}ms)",
        fg="green",
    )
    # ADR-0006 PR-A: name the secret-bearing files the redaction gate skipped
    # and surface non-redaction per-file errors (previously count-only /
    # silent). The shell deliberately has no inline force-unsafe syntax
    # (mirrors _cmd_add), so the bypass hint names the CLI command to run.
    from memtomem.cli._index_progress import (
        print_blocked_summary,
        print_exempted_summary,
        print_index_errors,
    )

    print_blocked_summary(
        blocked=stats.blocked_files,
        blocked_paths=stats.blocked_paths,
        blocked_project_shared=stats.blocked_project_shared_files,
        bypass_hint=(
            f"run `mm index --force-unsafe {path}` (outside the shell) to "
            "index the non-project_shared files anyway (audit-logged)."
        ),
    )
    print_exempted_summary(
        exempted=stats.exempted_files,
        exempted_paths=stats.exempted_paths,
    )
    print_index_errors(
        stats.errors,
        retryable_errors=stats.retryable_errors,
        retry_hint=f"run `mm index {path}` outside the shell once the chunk store is reachable.",
    )
